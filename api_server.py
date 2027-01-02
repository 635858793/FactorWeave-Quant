from loguru import logger
"""
api_server.py
RESTful API主服务

用法示例：
    # 启动API服务
    python api_server.py
    # 获取股票列表
    curl http://localhost:8000/api/stock/list
    # 回测
    curl -X POST http://localhost:8000/api/backtest -H "Content-Type: application/json" -d '{"code": "sh600000", "strategy": "MA"}'
    # 获取板块资金流排行榜
    curl http://localhost:8000/api/sector/fund-flow/ranking?date_range=today&sort_by=main_net_inflow
    # 获取板块历史趋势
    curl http://localhost:8000/api/sector/fund-flow/trend/BK0001?period=30
    # 获取板块分时资金流
    curl http://localhost:8000/api/sector/fund-flow/intraday/BK0001?date=2024-01-01
    # 混合推荐
    curl -X POST http://localhost:8000/api/hybrid/recommendation -H "Content-Type: application/json" -d '{"user_id": "user_1", "context": {"risk_level": "medium"}, "stock_codes": ["000001", "000002"]}'
"""
import json
import os
import secrets
import threading
from collections import defaultdict

from fastapi import FastAPI, Query, HTTPException, BackgroundTasks, Request, Response
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from typing import List, Dict, Any, Optional
import uvicorn
import asyncio
import time
from core.services.ai_stock_selector_service import AIStockSelector
import pandas as pd
from datetime import datetime
from core.services.unified_data_manager import UnifiedDataManager
from utils.data_preprocessing import kdata_preprocess as _kdata_preprocess
import numpy as np

try:
    from backtest.unified_backtest_engine import UnifiedBacktestEngine, BacktestLevel
except ImportError:
    UnifiedBacktestEngine = None
    BacktestLevel = None

try:
    from core.services.analysis_service import AnalysisService
except ImportError:
    AnalysisService = None

try:
    from optimization.algorithm_optimizer import AlgorithmOptimizer
except ImportError:
    AlgorithmOptimizer = None

# 假设有全局data_manager实例
from core.services.unified_data_manager import get_unified_data_manager
from core.containers import get_service_container
from core.security.cwe_defenses import sanitize_error_message as _sanitize_err
import math as _math
def _safe_err(e): return _sanitize_err(e)
def _json_safe(o, _depth=0, _seen=None):
    """JSON 安全化:非有限->None;循环引用/超深嵌套->None 不递归爆栈。

    iter222B:此前自引用 dict/list 与深嵌套直接 RecursionError 变 500,
    且 numpy 标量原样穿透可能序列化失败。深度上限 32(业务结果远浅于此)。
    """
    if _depth > 32:
        return None
    if isinstance(o, bool) or o is None or isinstance(o, str):
        return o
    if isinstance(o, int):
        return o
    if isinstance(o, float):
        return o if _math.isfinite(o) else None
    # numpy/Decimal 等数值标量归一(不引入 numpy 依赖判断)
    if type(o).__module__.startswith('numpy') or type(o).__name__ == 'Decimal':
        try:
            _f = float(o)
        except (TypeError, ValueError, OverflowError):
            return None
        return _f if _math.isfinite(_f) else None
    if isinstance(o, (dict, list, tuple, set, frozenset)):
        _seen = set() if _seen is None else _seen
        if id(o) in _seen:
            return None  # 循环引用截断披露为 null,不爆栈
        _seen = _seen | {id(o)}
        if isinstance(o, dict):
            return {str(k): _json_safe(v, _depth + 1, _seen)
                    for k, v in o.items()}
        return [_json_safe(v, _depth + 1, _seen) for v in o]
    return o


_IDENTITY_KEYS = ('code', 'symbol', 'stock_code', 'ts_code', 'ticker')
_TIME_KEYS = ('date', 'datetime', 'timestamp', 'time', 'trade_date')


def _request_identity(params, *, required=False):
    """请求身份别名全互核:code/symbol/stock_code/ts_code/ticker 任一
    冲突/空/非字符串 400,不再只看 code or symbol 取首遮盖冲突。"""
    _vals = []
    for _k in _IDENTITY_KEYS:
        if _k in params and params.get(_k) is not None:
            _v = params.get(_k)
            if not isinstance(_v, str) or not _v.strip():
                raise HTTPException(status_code=400,
                                    detail=f"{_k} 须非空字符串身份")
            _vals.append(_v.strip())
    if not _vals:
        if required:
            raise HTTPException(status_code=400, detail="缺少标的身份")
        return None
    from core.symbol_identity import identity_conflict as _icf
    if _icf(_vals):
        raise HTTPException(status_code=400, detail="请求身份别名互斥")
    return _vals[0]


def _validate_df_identity(df, expected=None):
    """DataFrame 全身份列(含 ticker)互核且与 expected 一致;坏行 400。"""
    from core.symbol_identity import (validate_identity_columns,
                                      identity_conflict, is_valid_identity_value)
    try:
        validate_identity_columns(df, expected=expected)
    except ValueError as _e:
        raise HTTPException(status_code=400, detail=str(_e))
    if 'ticker' in df.columns:
        _raw = list(df['ticker'])
        if any(not is_valid_identity_value(v) for v in _raw):
            raise HTTPException(status_code=400, detail="身份列ticker含无效/空身份")
        _vals = list(dict.fromkeys(str(v).strip() for v in _raw))
        if len(_vals) != 1 or identity_conflict(
                _vals + ([expected] if expected else [])):
            raise HTTPException(status_code=400, detail="身份列ticker与标的互斥")


def _parse_time_axis(values, name):
    """时间轴严格解析:NaT/不可解析/bool/数值非 YYYYMMDD 拒绝。"""
    import datetime as _dt
    _out = []
    for _v in values:
        if isinstance(_v, bool) or _v is None:
            raise HTTPException(status_code=400, detail=f"{name} 时间非法")
        if isinstance(_v, (int, float)) or type(_v).__module__.startswith('numpy'):
            _f = float(_v)
            _s = str(int(_f)) if _math.isfinite(_f) and _f == int(_f) else ''
            try:
                if len(_s) == 8:
                    _out.append(pd.Timestamp(_dt.datetime.strptime(_s, '%Y%m%d')))
                elif len(_s) == 14:
                    _out.append(pd.Timestamp(
                        _dt.datetime.strptime(_s, '%Y%m%d%H%M%S')))
                else:
                    raise ValueError('numeric日期须YYYYMMDD')
            except ValueError:
                raise HTTPException(status_code=400, detail=f"{name} 时间非法")
            continue
        _ts = pd.to_datetime(_v, errors='coerce')
        if pd.isna(_ts):
            raise HTTPException(status_code=400, detail=f"{name} 时间不可解析")
        _out.append(pd.Timestamp(_ts))
    try:
        return pd.DatetimeIndex(_out)
    except Exception:
        raise HTTPException(status_code=400, detail=f"{name} 时间时区混杂")


def _validate_df_times(df, *, require=False, allow_duplicate=False):
    """全时间别名列+DatetimeIndex 互核/未来/重复门(iter222B)。

    此前只取 date 一列,其余别名列未来/冲突被忽略。返回规范时间轴或 None。
    """
    _axes = []
    if isinstance(df.index, pd.DatetimeIndex):
        _axes.append(('index', df.index))
    for _c in _TIME_KEYS:
        if _c in df.columns:
            _axes.append((_c, _parse_time_axis(list(df[_c]), _c)))
    if not _axes:
        if require:
            raise HTTPException(status_code=400, detail="缺少时间列,无法校验未来/重复")
        return None
    from core.future_gate import axis_has_future as _ahf
    for _name, _times in _axes:
        if _times.isna().any():
            raise HTTPException(status_code=400, detail=f"{_name} 含 NaT")
        if _ahf(_times):
            raise HTTPException(status_code=400, detail=f"{_name} 含未来时间")
        if not allow_duplicate and _times.duplicated().any():
            raise HTTPException(status_code=400, detail=f"{_name} 时间重复")
    for _i in range(len(_axes)):
        for _j in range(_i + 1, len(_axes)):
            _a, _b = _axes[_i][1], _axes[_j][1]
            if len(_a) != len(_b) or (_a.tz is None) != (_b.tz is None):
                raise HTTPException(status_code=400, detail="时间别名列长度/时区冲突")
            _an = _a.tz_convert('UTC').tz_localize(None) if _a.tz is not None else _a
            _bn = _b.tz_convert('UTC').tz_localize(None) if _b.tz is not None else _b
            if (_an.normalize() != _bn.normalize()).any():
                raise HTTPException(
                    status_code=400,
                    detail=f"时间别名冲突: {_axes[_i][0]} vs {_axes[_j][0]}")
            _a_day = bool((_an == _an.normalize()).all()) if len(_an) else True
            _b_day = bool((_bn == _bn.normalize()).all()) if len(_bn) else True
            if not _a_day and not _b_day and bool(
                    (abs((_an - _bn).total_seconds()) > 1).any()):
                raise HTTPException(
                    status_code=400,
                    detail=f"时间别名冲突: {_axes[_i][0]} vs {_axes[_j][0]}")
    return _axes[0][1]


def _result_state(result):
    """引擎/服务结果状态判定:('ok'|'degraded'|'failed', reasons)。

    iter222B:此前只查 error 键,status=failed/degraded、success=false、
    degraded/partial/stale 标记全被外层 success 洗白。
    """
    if not isinstance(result, dict) or not result:
        return 'failed', ['empty_result']
    from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
    _failed, _degraded = [], []
    for _k in ('error', 'errors', 'error_code', 'error_message'):
        _v = result.get(_k)
        if _v not in (None, '', 0, False, [], {}):
            _failed.append(_k)
    for _k in ('success', 'ok', 'passed'):
        if _k in result and (not _ivb(result.get(_k))
                             or not _sb(result.get(_k), default=False)):
            _failed.append(_k)
    _status = result.get('status')
    if _status is not None:
        _s = str(getattr(_status, 'value', _status)).strip().lower() \
            .replace('-', '_').replace(' ', '_')
        if _s in ('degraded', 'partial', 'stale', 'incomplete', 'truncated'):
            _degraded.append(f'status:{_s}')
        elif _s not in ('ok', 'success', 'succeeded', 'done', 'completed',
                        'complete', 'active', 'healthy', 'running',
                        'available', 'valid'):
            _failed.append(f'status:{_s or "empty"}')
    for _k in ('degraded', 'partial', 'stale', 'truncated', 'incomplete'):
        if _k in result and result.get(_k) is not None:
            if not _ivb(result.get(_k)):
                _degraded.append(f'{_k}:invalid')
            elif _sb(result.get(_k)):
                _degraded.append(_k)
    if _failed:
        return 'failed', _failed + _degraded
    if _degraded:
        return 'degraded', _degraded
    return 'ok', []


def _as_utc(ts):
    """解析为 tz-aware UTC Timestamp;naive 视为服务器本地时间。

    tz-aware 输入与 naive now 直接比较会 TypeError 被误判坏数据(503),
    统一转 UTC 后比较;日历年龄再转回本地日期算。
    """
    _t = pd.to_datetime(ts)
    if pd.isna(_t):
        return _t
    if getattr(_t, 'tzinfo', None) is None:
        _t = _t.tz_localize(datetime.now().astimezone().tzinfo)
    return _t.tz_convert('UTC')


def _local_date(ts_utc):
    return ts_utc.tz_convert(datetime.now().astimezone().tzinfo).normalize()


def _series_as_utc(s):
    """Series 版:混合偏移/naive 统一 UTC aware;naive 按本地时间解释。"""
    _t = pd.to_datetime(s, errors='coerce', utc=True)
    # utc=True 把 naive 当 UTC;naive 原值实为本地时间,需回偏一个本地偏移。
    # 仅当原列无任何 tz 标记时整体回偏(纯日期列回偏后本地日期不变)。
    try:
        _has_tz = any(getattr(v, 'tzinfo', None) is not None or
                      (isinstance(v, str) and (v.rstrip().endswith('Z') or
                       any(c in v[10:] for c in '+-') if len(v) > 10 else False))
                      for v in s)
    except Exception:
        _has_tz = True
    if not _has_tz:
        _off = datetime.now().astimezone().utcoffset()
        if _off:
            _t = _t - _off
    return _t

def _api_num(params, key, default=None, lo=None, hi=None, lo_exclusive=False):
    """API数值参数先验:bool/字符串/非有限/越界一律400,不进引擎变500/假success"""
    v = params.get(key, default)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not _math.isfinite(v):
        raise HTTPException(status_code=400, detail=f"{key} 须有限数值")
    if lo is not None and (v <= lo if lo_exclusive else v < lo):
        raise HTTPException(status_code=400, detail=f"{key} 超出下限 {lo}")
    if hi is not None and v > hi:
        raise HTTPException(status_code=400, detail=f"{key} 超出上限 {hi}")
    return float(v)

class _LazyDataManager:
    """Import/init DB on first use, not at module import (Docker health)."""
    _real = None
    _init_error = None
    _lock = threading.Lock()
    def _get(self):
        if _LazyDataManager._real is None:
            with _LazyDataManager._lock:
                if _LazyDataManager._real is None:
                    try:
                        _LazyDataManager._real = get_unified_data_manager()
                        _LazyDataManager._init_error = None
                    except Exception as e:
                        _LazyDataManager._init_error = str(e)
                        # 依赖初始化失败明确 503,不返 None/裸异常让后续 500
                        raise HTTPException(
                            status_code=503,
                            detail="数据管理器初始化失败,服务暂不可用") from e
        return _LazyDataManager._real
    def __getattr__(self, name):
        return getattr(self._get(), name)

data_manager = _LazyDataManager()

# 获取混合推荐引擎实例 (HVD-241-P2-C: 查询名必须匹配注册名)
# Why: register 默认名 = class.__name__ = 'HybridRecommendationEngine' (service_registry.py:98),
#      原查询 'hybrid_recommendation_engine' (snake_case) → get_service_info_by_name 字典直查
#      永不命中 → HTTP API 永久 503 (R241-D 子智能体 + 主智能体验证)
_bootstrapped=False
_bootstrap_lock=threading.Lock()
_bootstrap_error=None
_bootstrap_last_attempt=0.0
def _ensure_bootstrapped():
    global _bootstrapped, _bootstrap_error, _bootstrap_last_attempt
    import time as _t
    if _bootstrapped and not _bootstrap_error: return
    if _bootstrap_error and _t.time() - _bootstrap_last_attempt < 30:
        return  # 失败/降级退避重试,防每请求全量重试且不永久锁定
    with _bootstrap_lock:
        if _bootstrapped and not _bootstrap_error: return
        _bootstrapped=False
        _bootstrap_last_attempt = _t.time()
        try:
            from core.services.service_bootstrap import bootstrap_services, get_bootstrap_report
            if bootstrap_services():
                _bootstrapped=True
                _rep = get_bootstrap_report()
                _bootstrap_error = ('degraded:' + ','.join(_rep['failed_services'])) if _rep['failed_services'] else None
            else:
                _bootstrap_error = 'bootstrap_failed:' + ','.join(get_bootstrap_report()['failed_services'])
        except Exception as e:
            _bootstrap_error = f"{type(e).__name__}: {e}"
            logger.warning(f"service bootstrap failed (degraded): {type(e).__name__}")

async def get_hybrid_engine():
    """获取混合推荐引擎实例"""
    _ensure_bootstrapped()
    try:
        container = get_service_container()
        if container:
            engine = container.get_service('HybridRecommendationEngine')
            if engine and hasattr(engine, 'is_initialized') and engine.is_initialized:
                return engine
        return None
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取混合推荐引擎失败: {e}")
        return None

# 获取策略服务实例 (HVD-241-P2-C: 同上, 查询名 'strategy_service' → 注册名 'StrategyService')
def _paginate(result, limit, offset):
    """列表分页: 返回 (page, total); limit 已由 Query 约束 <=100。"""
    total = len(result)
    return result[offset:offset + limit], total

def _parse_tags(tags):
    if not isinstance(tags, str) or len(tags) > 2048:
        raise HTTPException(status_code=400, detail="tags 过长")
    tag_list = [t.strip() for t in tags.split(',') if t.strip()]
    if not tag_list or len(tag_list) > 50 or any(len(t) > 64 for t in tag_list):
        raise HTTPException(status_code=400, detail="tags 须为 1..50 个且单标签<=64字")
    return tag_list

def _page_slice(items, limit, offset):
    items = list(items) if items is not None else []
    return items[offset:offset + limit], len(items)

def _owner_id(request: Request):
    """租户 owner 隔离键: 只有显式 admin 才是本地/全量可见(None)。

    legacy 密钥默认非 admin, 按普通租户 'legacy' 隔离; 无租户上下文
    (中间件未注入) fail-closed 用哨兵 owner, 不放行全量。
    """
    tenant = getattr(getattr(request, "state", None), "tenant", None)
    if tenant is None:
        return "__unauthenticated__"
    if getattr(tenant, "is_admin", False) is True:
        return None
    return getattr(tenant, "tenant_id", None) or "__unauthenticated__"


def _mark_compute_started(request) -> None:
    """标记贵计算已启动: 此后失败中间件不再退款配额(防白嫖计算)。"""
    try:
        if request is not None:
            request.state.compute_started = True
    except Exception:
        pass


def get_strategy_service():
    """获取策略服务实例"""
    _ensure_bootstrapped()
    try:
        container = get_service_container()
        if container:
            service = container.get_service('StrategyService')
            if service:
                return service
        return None
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取策略服务失败: {e}")
        return None


# 台账P11: 限流/并发上限为进程内计数, 多worker会按进程数翻倍失效。
# 部署形态单worker(Dockerfile CMD无--workers); 显式多worker环境直接拒绝启动,
# 防误扩后限流静默失效。真多worker需先把计数迁共享存储。
for _w_env in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "FACTOR_WORKERS"):
    try:
        if int(os.environ.get(_w_env, "1") or 1) > 1:
            raise RuntimeError(
                f"{_w_env}>1 不支持: 限流/并发计数为进程内状态,"
                "多worker会翻倍失效; 先迁共享存储再扩")
    except ValueError:
        raise RuntimeError(f"{_w_env} 非整数: {os.environ.get(_w_env)!r}")

_rate_limit_store = defaultdict(list)
_rate_limit_lock = threading.Lock()


def rate_limit_check(client_ip: str, max_requests: int = 60, window: int = 60) -> bool:
    now = time.monotonic()  # 墙钟跳变(NTP/改时)不得清空或锁死限流窗
    with _rate_limit_lock:
        if len(_rate_limit_store) > 10000:  # bound memory under IP churn
            for ip in [k for k, v in _rate_limit_store.items()
                       if not v or now - v[-1] >= window]:
                del _rate_limit_store[ip]
            while len(_rate_limit_store) >= 10000 and client_ip not in _rate_limit_store:
                _oldest = min(_rate_limit_store,
                              key=lambda k: _rate_limit_store[k][-1] if _rate_limit_store[k] else 0)
                del _rate_limit_store[_oldest]  # 硬顶淘汰最旧,活跃churn不无界
        _rate_limit_store[client_ip] = [t for t in _rate_limit_store[client_ip] if 0 <= now - t < window]
        if len(_rate_limit_store[client_ip]) >= max_requests:
            return False
        _rate_limit_store[client_ip].append(now)
        return True


def _generate_backtest_risk_report(returns, portfolio_weights=None, trading_volumes=None):
    """R273-C (2026-08-09): 回测结果后处理 → RiskEvaluator 四维综合风险报告。

    Why: RiskEvaluator.generate_comprehensive_risk_report 此前全仓库 0 消费
         (R273 高价值死代码, 价值 7/10, 无同等功能等价物), 接入回测接口形成
         真实调用链: 回测完成 → 提取 returns 序列 → 生成综合风险报告 → 附加结果。
    Args:
        returns: 策略收益率序列 (pd.Series)
        portfolio_weights: 组合权重 dict (组合回测时传入, 触发集中度 HHI 评估)
        trading_volumes: 交易量序列 (可选, 触发流动性评估)
    Returns:
        综合风险报告 dict (market/concentration/liquidity/operational 四维 +
        risk_summary/recommendations/overall_risk_level); 失败降级返回 None,
        不阻断回测结果返回 (db_path 默认 data/factorweave_system.sqlite,
        生产环境存在; 缺失时模型风险指标内部降级跳过)。
    """
    try:
        from evaluation.risk_evaluation import create_risk_evaluator
        evaluator = create_risk_evaluator()
        return evaluator.generate_comprehensive_risk_report(
            returns=returns,
            portfolio_weights=portfolio_weights,
            trading_volumes=trading_volumes
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"生成回测风险报告失败(降级, 不影响回测结果): {e}")
        return None


_default_key_warning = False
_env_key = os.environ.get("HIKYUU_API_KEY")
def _key_entropy_ok(k):
    # 熵门槛: >=32 字符且字符多样性足够 (旧版 16 个 'a' 也能过)
    return (bool(k) and len(k) >= 32 and len(set(k)) >= 12
            and k.lower() not in ("password","123456","admin","test","letmein","qwerty")
            and not any(t in k.lower() for t in ("your-","your_","change-me","changeme","example","placeholder")))
if _key_entropy_ok(_env_key):
    API_KEY = _env_key
else:
    API_KEY = secrets.token_urlsafe(32)  # ephemeral; set HIKYUU_API_KEY for stable auth
    _default_key_warning = True
    import sys as _sys
    print("WARNING: HIKYUU_API_KEY unset/weak (<32 chars or low entropy); "
          "using ephemeral key, auth will break on restart. Set a strong key.",
          file=_sys.stderr)


from core.api_tenancy import TenantStore, hash_key as _hash_key
from core.paths import resolve_data_path as _resolve_data_path
# db_path 走配置且相对路径锚定数据根绝对解析,不随 cwd 漂移分叉两份库
_tenants = TenantStore(db_path=str(_resolve_data_path(
    os.environ.get("FACTOR_TENANT_DB", "data/tenants.sqlite"))))
_plan = os.environ.get("HIKYUU_PLAN", "free")
# legacy 密钥默认非管理员、正常计量; 管理员须显式 HIKYUU_LEGACY_ADMIN=1
_legacy_admin = os.environ.get("HIKYUU_LEGACY_ADMIN", "").strip().lower() in ("1", "true", "yes")
try:
    _tenants.register_hash("legacy", _plan, _hash_key(API_KEY),
                           allow_reserved=True, is_admin=_legacy_admin)
except Exception:
    logger.error(f"invalid HIKYUU_PLAN={_plan!r}, falling back to free")
    _tenants.register_hash("legacy", "free", _hash_key(API_KEY),
                           allow_reserved=True, is_admin=_legacy_admin)

from core.api_security import SecurityMiddleware


app = FastAPI(title="FactorWeave-Quant量化交易API", version="1.0.0", docs_url=None, redoc_url=None, openapi_url=None)

app.add_middleware(SecurityMiddleware, tenants=_tenants, rate_limit_check=rate_limit_check)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:8000"],
    allow_credentials=False,  # API-key header auth, no cookies
    allow_methods=["GET","POST","PUT","DELETE"],
    allow_headers=["Content-Type","X-API-Key"],
)


@app.get("/")
def read_root():
    return {"message": "FactorWeave-Quant量化交易API服务"}


@app.get("/api/usage")
def usage(request: Request):
    """Tenant plan/quota/usage (metering skeleton; billing charges later)."""
    return getattr(request.state, "usage", {"detail": "no usage recorded"})


@app.get("/api/health")
def health_check():
    degraded = []
    if UnifiedBacktestEngine is None:
        degraded.append("backtest_engine_unavailable")
    if AnalysisService is None:
        degraded.append("analysis_service_unavailable")
    if _LazyDataManager._init_error:
        degraded.append("data_manager_init_failed")
    if _bootstrap_error:
        degraded.append("bootstrap_degraded")
    elif not _bootstrapped:
        degraded.append("not_initialized")
    return {"status": "degraded" if degraded else "healthy",
            "service": "FactorWeave-Quant UI API", "degraded": degraded}


@app.get("/api/readiness")
def readiness_check():
    """就绪探针: 依赖不可用时 503 (health 只是存活探针, 恒 200 会让
    负载均衡把流量打到已降级的实例)。"""
    degraded = []
    if UnifiedBacktestEngine is None:
        degraded.append("backtest_engine_unavailable")
    if AnalysisService is None:
        degraded.append("analysis_service_unavailable")
    _ensure_bootstrapped()
    if _bootstrap_error:
        degraded.append("bootstrap_failed" if not _bootstrapped else "bootstrap_degraded")
    try:
        data_manager._get()
    except Exception:
        degraded.append("data_manager_init_failed")
    if degraded:
        raise HTTPException(status_code=503, detail={"status": "not_ready", "degraded": degraded})
    return {"status": "ready", "degraded": []}


@app.get("/api/stock/list", response_model=List[Dict[str, Any]])
def get_stock_list(limit: int = 500, offset: int = 0, response: Response = None):
    """
    获取股票列表
    返回：
        List[Dict]，每个dict包含code、name、market等字段
    """
    if isinstance(limit,bool) or not isinstance(limit,int) or not (1<=limit<=5000):
        raise HTTPException(status_code=400, detail="limit须1..5000整数(limit=0不钳制冒充)")
    if isinstance(offset,bool) or not isinstance(offset,int) or offset<0:
        raise HTTPException(status_code=400, detail="offset须非负整数")
    df = data_manager.get_stock_list()
    if df is None:
        raise HTTPException(status_code=503, detail={"error": "股票列表数据源不可用"})
    attrs = getattr(df, 'attrs', {}) or {}
    if attrs.get('error'):
        raise HTTPException(status_code=503, detail={"error": str(attrs['error'])})
    # 身份互核/重复/市场/新鲜度:坏列表不交付
    if df is not None and not df.empty:
        _idcs=[c for c in ('code','symbol','stock_code','ts_code','ticker') if c in df.columns]
        if not _idcs:
            raise HTTPException(status_code=503, detail="股票列表身份不可证")
        from core.symbol_identity import identity_conflict as _icf, a_share_market_code as _amc
        _keys=[]
        for _i in range(len(df)):
            _vals=[df[c].iloc[_i] for c in _idcs]
            if any(v is None or str(v).strip().lower() in ('','nan','none','nat') for v in _vals) or _icf(_vals):
                raise HTTPException(status_code=503, detail="股票列表身份冲突/空身份")
            _mkt,_bare=_amc(_vals[0])
            _keys.append(f"{_bare}.{_mkt}" if _mkt else str(_vals[0]).strip().upper())
            if 'market' in df.columns:
                _mv=str(df['market'].iloc[_i]).strip()
                _alias={'SH':'SH','SSE':'SH','上海':'SH','上交所':'SH','SZ':'SZ','SZSE':'SZ','深圳':'SZ','深交所':'SZ','BJ':'BJ','BSE':'BJ','北京':'BJ','北交所':'BJ','A股':_mkt}
                _mm=_alias.get(_mv.upper()) or _alias.get(_mv)
                if _mkt and _mm != _mkt:
                    raise HTTPException(status_code=503, detail="股票列表market与代码段不一致")
        if len(set(_keys)) != len(_keys):
            raise HTTPException(status_code=503, detail="股票列表重复标的")
    # 时间别名全互核(iter222B):此前 as_of or fetched_at or update_time
    # 取首,冲突/未来别名被遮盖;fetched_at 是抓取时刻不能冒充数据 as_of。
    from core.bool_parsing import strict_bool as _sb_list, is_valid_bool_value as _ivb_list
    _stale_list = _sb_list(attrs.get('stale')) or (
        'stale' in attrs and attrs.get('stale') is not None
        and not _ivb_list(attrs.get('stale')))
    _time_aliases = {}
    for _tk in ('as_of', 'fetched_at', 'update_time', 'updated_at',
                'last_update', 'last_update_time', 'timestamp'):
        if attrs.get(_tk) not in (None, ''):
            try:
                _tv = _as_utc(attrs.get(_tk))
            except Exception:
                raise HTTPException(status_code=503,
                                    detail=f"股票列表{_tk}不可解析")
            if pd.isna(_tv):
                raise HTTPException(status_code=503,
                                    detail=f"股票列表{_tk}不可解析")
            if _tv > pd.Timestamp.now(tz='UTC') + pd.Timedelta(minutes=5) \
                    and _local_date(_tv).tz_localize(None) > pd.Timestamp.now().normalize():
                raise HTTPException(status_code=503,
                                    detail=f"股票列表{_tk}为未来")
            _time_aliases[_tk] = _tv
    _asof_keys = [k for k in ('as_of', 'update_time', 'updated_at',
                              'last_update', 'last_update_time')
                  if k in _time_aliases]
    if 'fetched_at' in _time_aliases and _asof_keys:
        _latest_asof = max(_time_aliases[k] for k in _asof_keys)
        if _time_aliases['fetched_at'] < _latest_asof - pd.Timedelta(minutes=5):
            raise HTTPException(status_code=503,
                                detail="股票列表fetched_at早于as_of,时间别名冲突")
    # 行内时间列同样查未来;无 attrs as_of 时以列内最新时间为新鲜证据
    _col_latest = None
    if df is not None and not df.empty:
        for _tc in ('as_of', 'update_time', 'updated_at', 'fetched_at'):
            if _tc in df.columns:
                _parsed = _series_as_utc(df[_tc].astype(str))
                if _parsed.isna().any():
                    raise HTTPException(status_code=503,
                                        detail=f"股票列表{_tc}列含不可解析时间")
                if (_parsed > pd.Timestamp.now(tz='UTC')
                        + pd.Timedelta(minutes=5)).any() and (
                        _parsed.max() > pd.Timestamp.now(tz='UTC')
                        + pd.Timedelta(days=1)):
                    raise HTTPException(status_code=503,
                                        detail=f"股票列表{_tc}列含未来时间")
                _col_latest = _parsed.max() if _col_latest is None \
                    else max(_col_latest, _parsed.max())
    _ao = min((_time_aliases[k] for k in _asof_keys), default=None)
    if _ao is None:
        _ao = _col_latest
    if _ao is not None:
        if (pd.Timestamp.now().normalize()
                - _local_date(_ao).tz_localize(None)).days > 7:
            _stale_list = True
    else:
        _stale_list = True  # 无as_of不可证新鲜,披露degraded
    total = len(df) if df is not None else 0
    if response is not None:
        response.headers['X-Total-Count'] = str(total)
        response.headers['X-Truncated'] = 'true' if offset + limit < total else 'false'
        _sb=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool
        _ivb=__import__('core.bool_parsing',fromlist=['is_valid_bool_value']).is_valid_bool_value
        if _sb(attrs.get('degraded')) or _sb(attrs.get('partial')) or _stale_list or any(
                k in attrs and attrs.get(k) is not None and not _ivb(attrs.get(k))
                for k in ('degraded', 'partial')):
            response.headers['X-Degraded'] = 'true'
        if _stale_list:
            response.headers['X-Stale'] = 'true'
        if attrs.get('markets_missing'):
            response.headers['X-Markets-Missing'] = ','.join(map(str, attrs['markets_missing']))
    if df is not None and df.empty and response is not None:
        response.headers['X-Degraded'] = 'true'
        response.headers['X-Empty-Result'] = 'true'
    if df is not None and not df.empty:
        import math as _m
        return [{k:(None if isinstance(v,float) and not _m.isfinite(v) else v) for k,v in r.items()}
                for r in df.iloc[offset:offset+limit].to_dict(orient="records")]
    return []


@app.post("/api/backtest")
def run_backtest(params: Dict[str, Any], request: Request = None):
    """
    执行回测
    参数：
        params: {
            'data': List[Dict],      # 股票数据（DataFrame转dict）
            'signal_col': str,       # 信号列名，默认'signal'
            'price_col': str,        # 价格列名，默认'close'
            'initial_capital': float,# 初始资金，默认100000
            'commission_pct': float, # 手续费比例，默认万2.5(CostModel)
            'slippage_pct': float,  # 滑点比例，默认0.001
            'stop_loss_pct': float,  # 止损比例（可选）
            'take_profit_pct': float,# 止盈比例（可选）
            'max_holding_periods': int,  # 最大持有期（可选）
            'use_vectorized_engine': bool,  # 是否使用向量化引擎
            'auto_select_engine': bool,     # 是否自动选择引擎
        }
    返回：
        dict，包含回测结果和性能指标
    """
    try:
        if UnifiedBacktestEngine is None:
            raise HTTPException(status_code=503, detail="回测引擎不可用")

        # R273-B (2026-08-09): 组合回测分支 —— 多股票组合权重 + D/M/Q/BH 再平衡。
        # Why: PortfolioBacktestEngine 此前全仓库 0 消费 (R273 高价值死代码,
        #      价值 8/10, 无同等功能等价物), 接入回测接口形成真实调用链。
        # 请求格式: { 'portfolio_mode': True,
        #             'portfolio_data': {code: List[Dict] 或 {data: List[Dict]}},
        #             'portfolio_weights': {code: weight}, 'rebalance_frequency': 'M',
        #             'initial_capital': 1000000, 'backtest_level': 'professional' }
        from core.bool_parsing import strict_bool as _sb_bt, is_valid_bool_value as _ivb_bt
        if 'portfolio_mode' in params and not _ivb_bt(params.get('portfolio_mode')):
            raise HTTPException(status_code=400, detail="portfolio_mode 须布尔值")
        if _sb_bt(params.get('portfolio_mode')):
            if not params.get('portfolio_data'):
                raise HTTPException(status_code=400, detail="portfolio_mode 须带 portfolio_data")
            return _run_portfolio_backtest(params, request)

        stock_data = params.get('data', [])
        if not stock_data or not isinstance(stock_data, (list, dict)):
            raise HTTPException(status_code=400, detail="data 须非空 list[dict] 或列式 dict")
        if isinstance(stock_data, list) and not all(isinstance(r, dict) for r in stock_data):
            raise HTTPException(status_code=400, detail="data 行须 dict")
        if isinstance(stock_data, dict) and not all(
                isinstance(v, (list, tuple)) for v in stock_data.values()):
            raise HTTPException(status_code=400, detail="列式 data 值须 list")

        if _rows_exceeds(stock_data):
            raise HTTPException(status_code=413, detail="data rows > 200000")
        if _cols_exceeds(stock_data):
            raise HTTPException(status_code=413, detail="data cols > 200")
        _raw_keys = set(stock_data.keys()) if isinstance(stock_data, dict) else set().union(
            *(set(r.keys()) for r in stock_data)) if stock_data else set()
        if 'close' not in _raw_keys:
            raise HTTPException(status_code=400, detail="缺少必需列: ['close']")
        if isinstance(stock_data, dict) and len(
                {len(v) for v in stock_data.values()}) > 1:
            raise HTTPException(status_code=400, detail="列式 data 各列长度不一致")
        df = pd.DataFrame(stock_data)
        if df.empty:
            raise HTTPException(status_code=400, detail="data 为空")

        signal_col = params.get('signal_col', 'signal')
        price_col = params.get('price_col', 'close')
        if not isinstance(signal_col, str) or not isinstance(price_col, str):
            raise HTTPException(status_code=400, detail="signal_col/price_col 须字符串列名")
        if price_col not in df.columns:
            raise HTTPException(status_code=400, detail=f"缺少价格列: {price_col}")
        # 身份全列互核(iter222B):此前 break 只核首个身份列,ts_code/ticker
        # 冲突与空身份行被遮盖;请求别名同样全互核。时间别名未来/重复同门。
        _req_code = _request_identity(params)
        _validate_df_identity(df, expected=_req_code)
        _validate_df_times(df)
        _degraded_reasons = []
        if signal_col not in df.columns:
            # 缺信号列静默全填0会把传错列名伪装成零交易策略成功
            if not __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(params.get('allow_no_signal')):
                raise HTTPException(status_code=400, detail=f"缺少信号列: {signal_col}")
            df[signal_col] = 0.0
            _degraded_reasons.append('no_signal_column')
        # 空信号无覆盖证据标 degraded(安全默认,口径待主人确认):
        # 信号全零/全非有限时零交易结果不能冒充策略已验证。
        _sig = pd.to_numeric(df[signal_col], errors='coerce')
        if _sig.isna().all() or not (_sig.fillna(0) != 0).any():
            if 'no_signal_column' not in _degraded_reasons:
                _degraded_reasons.append('empty_signal_no_coverage')
        elif _sig.isna().any():
            _degraded_reasons.append('signal_nan_rows')

        initial_capital = _api_num(params, 'initial_capital', 100000, lo=0, lo_exclusive=True)
        # None -> UnifiedBacktestEngine CostModel defaults (万2.5/滑点0.1%);
        # explicit 0.001 here used to override them with the old 0.1% rate.
        commission_pct = _api_num(params, 'commission_pct', None, lo=0, hi=0.1)
        slippage_pct = _api_num(params, 'slippage_pct', None, lo=0, hi=0.1)
        stop_loss_pct = _api_num(params, 'stop_loss_pct', None, lo=0, hi=1, lo_exclusive=True)
        take_profit_pct = _api_num(params, 'take_profit_pct', None, lo=0, hi=10, lo_exclusive=True)
        max_holding_periods = params.get('max_holding_periods')
        if max_holding_periods is not None and (
                isinstance(max_holding_periods, bool)
                or not isinstance(max_holding_periods, int)
                or not (1 <= max_holding_periods <= 100000)):
            raise HTTPException(status_code=400, detail="max_holding_periods 须正整数")

        engine = UnifiedBacktestEngine(
            backtest_level=BacktestLevel.PROFESSIONAL if BacktestLevel else None,
            use_vectorized_engine=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(params.get('use_vectorized_engine', True), default=True),
            auto_select_engine=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(params.get('auto_select_engine', True), default=True)
        )

        _mark_compute_started(request)
        result = engine.run_backtest(
            data=df,
            signal_col=signal_col,
            price_col=price_col,
            initial_capital=initial_capital,
            commission_pct=commission_pct,
            slippage_pct=slippage_pct,
            stop_loss_pct=stop_loss_pct,
            take_profit_pct=take_profit_pct,
            max_holding_periods=max_holding_periods
        )

        # R273-C (2026-08-09): 回测结果后处理 → RiskEvaluator 综合风险报告
        # (从策略净值曲线提取收益序列, 生成四维风险评估附加到结果)。
        _risk_failed = False
        try:
            equity_curve = result.get('equity_curve') if isinstance(result, dict) else None
            if equity_curve is not None and len(equity_curve) > 1:
                returns_series = pd.Series(equity_curve).pct_change().dropna()
                if len(returns_series) > 1:
                    result['risk_report'] = _generate_backtest_risk_report(returns_series)
        except Exception as risk_err:
            _risk_failed = True
            logger.warning(f"回测风险报告附加失败(降级披露): {risk_err}")

        # 引擎失败/degraded 外层非纯 success(iter222B)
        _state, _reasons = _result_state(result)
        if _state == 'failed':
            raise HTTPException(
                status_code=422,
                detail=f"回测引擎失败/无有效结果,不报success: {_reasons}")
        if _risk_failed:
            _degraded_reasons.append('risk_report_failed')
        _degraded_reasons.extend(_reasons)
        logger.info(f"回测完成，结果: {list(result.keys())}")
        if _state == 'degraded' or _degraded_reasons:
            return {"result": "degraded", "degraded": True,
                    "degraded_reasons": _degraded_reasons,
                    "metrics": _json_safe(result)}
        return {"result": "success", "metrics": _json_safe(result)}

    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=422, detail=_safe_err(e))
    except Exception as e:
        logger.error(f"回测执行失败: {e}")
        raise HTTPException(status_code=500, detail=_safe_err(e))


def _rows_exceeds(data, cap=200000) -> bool:
    """R8: 行数 cap 须防列式 dict 绕过 ({close:[...]} len=列数)。"""
    if isinstance(data, dict):
        return any(isinstance(v, (list, tuple)) and len(v) > cap
                   for v in data.values())
    try:
        return len(data) > cap
    except TypeError:
        return True


def _cols_exceeds(data, cap=200) -> bool:
    """批次4: 列数 cap (此前无上限, 宽表建 DataFrame 内存放大)。"""
    if isinstance(data, dict):
        return len(data) > cap
    if isinstance(data, (list, tuple)):
        for row in data:
            if isinstance(row, dict) and len(row) > cap:
                return True
    return False


def _run_portfolio_backtest(params: Dict[str, Any], request: Request = None) -> Dict[str, Any]:
    """R273-B (2026-08-09): 组合回测执行 —— 真实调用链:
    create_portfolio_backtest_engine → run_portfolio_backtest → 风险报告后处理。

    请求格式:
        portfolio_mode: True (run_backtest 分支已校验)
        portfolio_data: {code: List[Dict]} 或 {code: {data: List[Dict]}},
                        每行含 date + close (或 returns)
        portfolio_weights: {code: 权重}
        rebalance_frequency: 'D'|'M'|'Q'|'BH' (默认 'M')
        initial_capital: 初始资金 (默认 1000000)
        backtest_level: 'basic'|'professional'|'institutional'|'investment_bank'
    """
    try:
        from backtest.unified_backtest_engine import create_portfolio_backtest_engine

        portfolio_data_raw = params.get('portfolio_data') or {}
        if not isinstance(portfolio_data_raw, dict) or not portfolio_data_raw:
            raise HTTPException(status_code=400, detail="组合数据不能为空")

        # R8: 组合标的数/总行数 cap, 防并集对齐内存放大
        if len(portfolio_data_raw) > 200:
            raise HTTPException(status_code=413, detail="组合标的数 > 200")
        _total_rows = 0
        for _rows in portfolio_data_raw.values():
            if isinstance(_rows, dict):
                _rows = _rows.get('data', [])
            if _rows_exceeds(_rows):
                return {"result": "error", "error": "组合单标的行数 > 200000", "metrics": {}}
            if _cols_exceeds(_rows):
                return {"result": "error", "error": "组合单标的列数 > 200", "metrics": {}}
            _total_rows += max((len(v) for v in _rows.values()
                                if isinstance(v, (list, tuple))), default=len(_rows)) \
                if isinstance(_rows, dict) else len(_rows or [])
            if _total_rows > 1000000:
                return {"result": "error", "error": "组合总行数 > 1000000", "metrics": {}}

        weights = params.get('portfolio_weights') or {}
        if not isinstance(weights, dict) or not weights:
            raise HTTPException(status_code=400, detail="portfolio_weights 须非空 dict")
        # 权重集合/总和/身份(iter222B):集合须与数据标的一一对应(别名
        # 规范化后),规范化重复拒绝,单权重 [0,1],总和 (0,1](余为现金)。
        def _canon_key(_c):
            if not isinstance(_c, str) or not _c.strip():
                raise HTTPException(status_code=400, detail=f"标的身份须非空字符串: {_c!r}")
            from core.symbol_identity import (a_share_market_code as _amc_pf,
                                              canonical_key as _ck_pf,
                                              identity_conflict as _icf_pf)
            if _icf_pf([_c]):
                raise HTTPException(status_code=400, detail=f"标的身份非法: {_c!r}")
            _mkt_pf, _bare_pf = _amc_pf(_c)
            return f"{_bare_pf}.{_mkt_pf}" if _mkt_pf else _ck_pf(_c)
        _data_canon = {}
        for _dc in portfolio_data_raw:
            _ck = _canon_key(_dc)
            if _ck in _data_canon:
                raise HTTPException(status_code=400,
                                    detail=f"组合标的规范化重复: {_dc!r}")
            _data_canon[_ck] = _dc
        _weight_canon = {}
        for _wk, _wv in weights.items():
            if isinstance(_wv, bool) or not isinstance(_wv, (int, float)) \
                    or not _math.isfinite(_wv) or not (0 <= _wv <= 1):
                raise HTTPException(status_code=400, detail=f"权重 {_wk} 须 [0,1] 有限数值")
            _ck = _canon_key(_wk)
            if _ck in _weight_canon:
                raise HTTPException(status_code=400,
                                    detail=f"权重标的规范化重复: {_wk!r}")
            _weight_canon[_ck] = _wk
        if set(_weight_canon) != set(_data_canon):
            raise HTTPException(
                status_code=400,
                detail="权重集合须与组合数据标的一一对应: "
                       f"缺权重={sorted(set(_data_canon)-set(_weight_canon))} "
                       f"多权重={sorted(set(_weight_canon)-set(_data_canon))}")
        _wsum = float(sum(float(v) for v in weights.values()))
        if not (0 < _wsum <= 1.0 + 1e-9):
            raise HTTPException(status_code=400,
                                detail=f"权重总和须 (0,1](余为现金): {_wsum}")
        # 别名键归一到数据键,引擎内权重/数据同键
        weights = {_data_canon[_ck]: float(weights[_weight_canon[_ck]])
                   for _ck in _data_canon}

        # 批次4: 建表本身是贵计算, 标记须在建表前 (此前建完才标记,
        # 建表期失败全额退款白嫖)
        _mark_compute_started(request)
        # {code: List[Dict] 或 {data: List[Dict]}} → {code: DataFrame(index=DatetimeIndex)}
        portfolio_data = {}
        _dropped_inputs = []
        _degraded_reasons = []
        _vol_parts = {}
        for code, rows in portfolio_data_raw.items():
            if isinstance(rows, dict) and 'data' in rows:
                rows = rows.get('data', [])
            if not rows:
                _dropped_inputs.append(code); continue
            if not isinstance(rows, (list, dict)) or (
                    isinstance(rows, list) and not all(isinstance(r, dict) for r in rows)):
                raise HTTPException(status_code=400, detail=f"标的 {code} 数据须 list[dict]")
            if isinstance(rows, dict) and len(
                    {len(v) for v in rows.values()
                     if isinstance(v, (list, tuple))}) > 1:
                raise HTTPException(status_code=400, detail=f"标的 {code} 列式数据长度不一致")
            df = pd.DataFrame(rows)
            if df.empty:
                _dropped_inputs.append(code); continue
            # 身份/时间全列门:行内身份与 key 互核,时间别名未来/重复拒绝,
            # 无时间列不再拿 RangeIndex 冒充 1970 日期。
            _validate_df_identity(df, expected=code)
            _times = _validate_df_times(df, require=True)
            _time_col = next((c for c in _TIME_KEYS if c in df.columns), None)
            if _time_col is not None:
                df = df.copy()
                df.index = _times
                df.index.name = 'date'
            if 'close' not in df.columns and 'returns' not in df.columns:
                _dropped_inputs.append(code); continue
            if 'close' in df.columns:
                _close = pd.to_numeric(df['close'], errors='coerce')
                _bad_close = int((_close.isna()
                                  | ~_close.apply(_math.isfinite)
                                  | (_close <= 0)).sum())
                if _bad_close == len(df):
                    raise HTTPException(status_code=400,
                                        detail=f"标的 {code} close 全为 NaN/非正")
                if _bad_close:
                    _degraded_reasons.append(
                        f"bad_close_bars:{code}:{_bad_close}")
            if 'returns' in df.columns:
                _rets = pd.to_numeric(df['returns'], errors='coerce')
                _bad_ret = int((_rets.isna()
                                | ~_rets.apply(_math.isfinite)).sum())
                if _bad_ret:
                    _degraded_reasons.append(
                        f"bad_returns_bars:{code}:{_bad_ret}")
            if 'volume' in df.columns:
                _w = weights.get(code)
                if isinstance(_w,(int,float)) and not isinstance(_w,bool):
                    _amt = pd.to_numeric(df['volume'],errors='coerce') * (pd.to_numeric(df['close'],errors='coerce') if 'close' in df.columns else 1.0) * float(_w)
                    _vol_parts[code] = pd.Series(_amt.values, index=df.index, dtype=float)
            portfolio_data[code] = df

        if not portfolio_data:
            raise HTTPException(status_code=400, detail="组合数据缺少 close/returns 列")
        _dropped_w = [c for c in _dropped_inputs if weights.get(c)]
        if _dropped_w:
            raise HTTPException(status_code=400,
                detail=f"被丢弃标的仍有权重,拒绝静默改组合: {_dropped_w}")
        level = params.get('backtest_level', 'professional')
        if level not in ('basic', 'professional', 'institutional', 'investment_bank'):
            raise HTTPException(status_code=400, detail=f"backtest_level 非法: {level!r}")
        initial_capital = _api_num(params, 'initial_capital', 1000000, lo=0, lo_exclusive=True)
        rebalance_frequency = params.get('rebalance_frequency', 'M')
        if rebalance_frequency not in ('D', 'W', 'M', 'Q', 'BH'):
            raise HTTPException(status_code=400, detail=f"rebalance_frequency 非法: {rebalance_frequency!r}")

        # 真实实例化 + 真实组合回测 (compute 已在建表前标记)
        engine = create_portfolio_backtest_engine(level=level)
        result = engine.run_portfolio_backtest(
            portfolio_data=portfolio_data,
            weights=weights,
            rebalance_frequency=rebalance_frequency,
            initial_capital=initial_capital
        )

        _state, _reasons = _result_state(result)
        if _state == 'failed':
            raise HTTPException(status_code=422,
                                detail=f"组合回测引擎失败/无有效结果,不报success: {_reasons}")
        _degraded_reasons.extend(_reasons)
        portfolio_metrics = result.get('portfolio_metrics', {})
        portfolio_result = result.get('portfolio_result')
        if portfolio_result is None or len(portfolio_result) == 0:
            raise HTTPException(status_code=422, detail="组合回测结果为空(标的可能全被跳过),不报success")
        if 'portfolio_value' not in getattr(portfolio_result, 'columns', []):
            raise HTTPException(status_code=422, detail="组合回测结果缺 portfolio_value")
        _equity = pd.to_numeric(portfolio_result['portfolio_value'],
                                errors='coerce')
        if _equity.isna().any() or not _equity.apply(_math.isfinite).all():
            raise HTTPException(status_code=422,
                                detail="组合回测 final_equity/净值曲线非有限,不报success")
        _final_equity = float(_equity.iloc[-1])
        if not _math.isfinite(_final_equity):
            raise HTTPException(status_code=422, detail="组合回测 final_equity 非有限")

        # 构建 JSON 安全返回 (DataFrame 不直接序列化)
        metrics = {
            'portfolio_mode': True,
            'portfolio_metrics': portfolio_metrics,
            'weights': result.get('weights', {}),
            'stocks': list(portfolio_data.keys()),
            'rebalance_frequency': rebalance_frequency,
            'initial_capital': initial_capital,
            'warnings': result.get('warnings', []),
            'gated_rebalance_trades': result.get('gated_rebalance_trades'),
            'ungated_symbols': result.get('ungated_symbols', []),
            'dropped_symbols': result.get('dropped_symbols', []),
            'dropped_inputs': _dropped_inputs,
            'stale_bars': result.get('stale_bars', {}),
            'unfilled_trades': result.get('unfilled_trades'),
            'total_costs': result.get('total_costs'),
            'degraded': bool(result.get('degraded') or _dropped_inputs
                             or _degraded_reasons),
            'degraded_reasons': _degraded_reasons,
            'weights_sum': _wsum,
            'cash_weight': max(0.0, 1.0 - _wsum),
        }
        if portfolio_result is not None and len(portfolio_result) > 0:
            metrics['final_equity'] = _final_equity
            metrics['equity_curve'] = [float(x) for x in _equity.tolist()]

            # R273-C: 组合收益序列 → 综合风险报告 (含集中度 HHI + 流动性)
            try:
                returns_series = portfolio_result['portfolio_returns'].dropna()
                if len(returns_series) > 1:
                    _agg_vol = None
                    if _vol_parts and set(_vol_parts) >= {c for c,w in weights.items() if isinstance(w,(int,float)) and not isinstance(w,bool) and w>0}:
                        _agg_vol = pd.concat(_vol_parts.values(), axis=1).sum(axis=1, min_count=len(_vol_parts))
                        _agg_vol = _agg_vol.reindex(returns_series.index)
                        if _agg_vol.isna().any(): _agg_vol = None
                    metrics['risk_report'] = _generate_backtest_risk_report(
                        returns_series,
                        portfolio_weights=weights,
                        trading_volumes=_agg_vol
                    )
                    metrics['liquidity_basis'] = 'weighted_amount_all_symbols' if _agg_vol is not None else 'unavailable_missing_volume'
            except Exception as _risk_err:
                _degraded_reasons.append('risk_report_failed')
                metrics['degraded'] = True
                metrics['degraded_reasons'] = _degraded_reasons
                logger.warning(f"组合风险报告失败(降级披露): {_risk_err}")

        if metrics['degraded']:
            return {"result": "degraded", "degraded": True,
                    "degraded_reasons": _degraded_reasons,
                    "metrics": _json_safe(metrics)}
        return {"result": "success", "metrics": _json_safe(metrics)}

    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=422, detail=_safe_err(e))
    except Exception as e:
        logger.error(f"组合回测执行失败: {e}")
        raise HTTPException(status_code=500, detail=_safe_err(e))


@app.post("/api/analyze")
def run_analysis(params: Dict[str, Any], request: Request = None):
    """
    执行分析
    参数：
        params: {
            'stock_code': str,        # 股票代码
            'analysis_type': str,     # 分析类型：comprehensive, technical, fundamental
            'kline_data': List[Dict], # K线数据（可选）
        }
    返回：
        dict，包含分析结果
    """
    try:
        if AnalysisService is None:
            raise HTTPException(status_code=503, detail="分析服务不可用")

        stock_code = params.get('stock_code', '')
        if not isinstance(stock_code, str) or not stock_code.strip():
            raise HTTPException(status_code=400, detail="stock_code 须非空字符串")
        _request_identity(params, required=True)  # 别名冲突不取首
        # 身份校验后才拼查询:非法/市场冲突 422,规范为 CODE.MKT 防串号
        from core.symbol_identity import a_share_market_code as _amc_analyze
        _mkt_a, _bare_a = _amc_analyze(stock_code)
        if _mkt_a is None:
            raise HTTPException(status_code=422, detail="stock_code 身份非法")
        stock_code = f"{_bare_a}.{_mkt_a}"

        analysis_type = params.get('analysis_type', 'comprehensive')
        if analysis_type not in ('comprehensive', 'technical'):
            # fundamental 未实现, 不卖空气: 明示不支持且不计量计算
            raise HTTPException(status_code=400, detail=f"analysis_type {analysis_type} 未实现")
        kline_data = params.get('kline_data', [])
        if kline_data and not isinstance(kline_data, (list, dict)):
            raise HTTPException(status_code=400, detail="kline_data 须 list[dict] 或列式 dict")
        if kline_data and (_rows_exceeds(kline_data) or _cols_exceeds(kline_data)):
            raise HTTPException(status_code=413, detail="kline_data rows/cols exceeds cap")
        _kline_latest = None
        if kline_data:
            if isinstance(kline_data, list) and not all(
                    isinstance(r, dict) for r in kline_data):
                raise HTTPException(status_code=400, detail="kline_data 行须 dict")
            if isinstance(kline_data, dict) and (
                    not all(isinstance(v, (list, tuple))
                            for v in kline_data.values())
                    or len({len(v) for v in kline_data.values()}) > 1):
                raise HTTPException(status_code=400,
                                    detail="列式 kline_data 值须等长 list")
            _kdf = pd.DataFrame(kline_data)
            if _kdf.empty:
                raise HTTPException(status_code=400, detail="kline_data 为空")
            # 请求 K 线身份/未来/重复/别名门(iter222B):此前直送服务,
            # 错票/未来 bar 可洗成当前标的分析。
            _validate_df_identity(_kdf, expected=stock_code)
            _ktimes = _validate_df_times(_kdf)
            if _ktimes is not None and len(_ktimes):
                _kline_latest = _ktimes.max()

        from utils.async_utils import run_async_safe
        from core.containers import get_service_container

        _ensure_bootstrapped()  # 首调用不依赖其他端点先拉起服务(此前恒503)
        async def run_analysis_async():
            container = get_service_container()
            if container:
                analysis_service = container.get_service('AnalysisService')
                if analysis_service:
                    # 迭代101: 服务端取数路径同样标记计算开始, 防失败退款绕过计量
                    _mark_compute_started(request)
                    return await analysis_service.analyze_stock(
                        stock_code=stock_code,
                        analysis_type=analysis_type,
                        kline_data=kline_data if kline_data else None
                    )
            return None

        result = run_async_safe(run_analysis_async())

        if result is None:
            raise HTTPException(status_code=503, detail="分析服务返回为空")

        if not isinstance(result, dict) or not result:
            raise HTTPException(status_code=503, detail="分析服务返回为空")
        _ind = result.get("indicators") if isinstance(result.get("indicators"), dict) else None
        _trend = ((result.get("technical_summary") or {}).get("trend")
                  if isinstance(result.get("technical_summary"), dict) else None)
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb_an
        # 身份字段全互核含 ts_code/ticker(iter222B):任一冲突即降级
        _id_bad = any(
            (not isinstance(result.get(_k), str) or not result.get(_k).strip()
             or __import__('core.symbol_identity', fromlist=['identity_conflict']).identity_conflict(
                 [result.get(_k), stock_code]))
            for _k in ("stock_code", "symbol", "code", "ts_code", "ticker")
            if _k in result)
        _state, _reasons = _result_state(result)
        if _id_bad:
            _reasons.append('identity_conflict')
        if "data_available" in result and (
                not _ivb_an(result.get("data_available"))
                or not _sb(result.get("data_available"), default=False)):
            _reasons.append('data_unavailable')
        if _ind is not None and not _ind:
            _reasons.append('empty_indicators')
        if _trend == "unknown":
            _reasons.append('trend_unknown')
        # stale/as_of 时间别名门:未来/陈旧/冲突/不可解析均降级披露,
        # 无 as_of 且无请求 K 线时间证据时新鲜度不可证同样降级。
        _time_vals = {}
        for _tk in ('as_of', 'fetched_at', 'update_time', 'updated_at',
                    'timestamp', 'data_date', 'trade_date'):
            if result.get(_tk) not in (None, ''):
                try:
                    _tv = _as_utc(result.get(_tk))
                    if pd.isna(_tv):
                        raise ValueError('nat')
                    _time_vals[_tk] = _tv
                except Exception:
                    _reasons.append(f'{_tk}_unparseable')
        _now_utc = pd.Timestamp.now(tz='UTC')
        for _tk, _tv in _time_vals.items():
            if _tv > _now_utc + pd.Timedelta(minutes=5) and \
                    _local_date(_tv).tz_localize(None) > pd.Timestamp.now().normalize():
                _reasons.append(f'{_tk}_future')
        _asof_vals = [_time_vals[k] for k in
                      ('as_of', 'update_time', 'updated_at', 'data_date',
                       'trade_date') if k in _time_vals]
        if 'fetched_at' in _time_vals and _asof_vals and \
                _time_vals['fetched_at'] < max(_asof_vals) - pd.Timedelta(minutes=5):
            _reasons.append('fetched_at_before_as_of')
        _effective_asof = min(_asof_vals) if _asof_vals else None
        if _effective_asof is None and _kline_latest is not None:
            _kl = _kline_latest
            _effective_asof = _kl.tz_convert('UTC') if getattr(_kl, 'tzinfo', None) \
                else _as_utc(_kl)
        if _effective_asof is None:
            _reasons.append('as_of_missing')
        elif (pd.Timestamp.now().normalize()
              - _local_date(_effective_asof).tz_localize(None)).days > 7:
            _reasons.append('as_of_stale')
        if _state != 'ok' or _reasons:
            return {"result": "degraded", "degraded": True,
                    "degraded_reasons": _reasons,
                    "degraded_reason": "指标为空或趋势未知(样本不足)"
                    if ('empty_indicators' in _reasons
                        or 'trend_unknown' in _reasons) else "数据不可用/降级",
                    "analysis": _json_safe(result)}
        if analysis_type == "comprehensive":
            # 基本面未实现:外层 degraded,不再 success+degraded 矛盾契约
            return {"result": "degraded", "degraded": True,
                    "degraded_reasons": ['fundamental_not_implemented'],
                    "note": "comprehensive基本面部分未实现,仅技术分析",
                    "analysis": _json_safe(result)}
        return {"result": "success", "analysis": _json_safe(result)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"分析执行失败: {e}")
        raise HTTPException(status_code=500, detail=_safe_err(e))


@app.post("/api/ai/select_stocks")
def ai_select_stocks(params: Dict[str, Any], request: Request = None):
    """
    AI智能选股API
    参数：
        params: {
            'stock_data': List[Dict],  # 股票特征数据（DataFrame转dict）
            'criteria': Dict,          # 选股条件
            'model_type': str          # 选股模型类型，可选
        }
    返回：
        dict: {'selected': [股票代码], 'explanations': {代码: 理由}}
    """
    stock_data = params.get('stock_data', [])
    criteria = params.get('criteria', {}) or {}
    model_type = params.get('model_type', 'ml')
    if not stock_data or not isinstance(stock_data, (list, dict)):
        raise HTTPException(status_code=400, detail="stock_data 须非空 list[dict] 或列式 dict")
    if isinstance(stock_data, list) and not all(isinstance(r, dict) for r in stock_data):
        raise HTTPException(status_code=400, detail="stock_data 行须 dict")
    if not isinstance(criteria, dict):
        raise HTTPException(status_code=400, detail="criteria 须 dict")
    for _ck, _cv in criteria.items():
        if _ck == 'industry':
            if not isinstance(_cv, str):
                raise HTTPException(status_code=400, detail="criteria.industry 须字符串")
        elif isinstance(_cv, bool) or not isinstance(_cv, (int, float)) or not _math.isfinite(_cv):
            raise HTTPException(status_code=400, detail=f"criteria.{_ck} 须有限数值")
    if _rows_exceeds(stock_data, cap=20000) or _cols_exceeds(stock_data):
        raise HTTPException(status_code=413, detail="stock_data rows/cols exceeds cap")
    _mark_compute_started(request)  # 建表/预处理即贵计算, 标记须在此之前
    df = pd.DataFrame(stock_data)
    try:
        df = _kdata_preprocess(df, context="API选股")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=_safe_err(e))
    if df is None or df.empty:
        raise HTTPException(status_code=400, detail="数据全部无效或缺失关键字段")
    selector = AIStockSelector(model_type=model_type)
    try:
        selected = selector.select_stocks(df, criteria)
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=422, detail=_safe_err(e))
    _expl_codes = list(selected)[:500]  # 解释逐股计算上限(迭代102)
    explanations = {code: selector.explain_selection(
        code) for code in _expl_codes}
    # 本接口从不训练/加载模型: 明示仅因子过滤, 不冒充 AI 预测
    return {"selected": selected, "explanations": explanations,
            "explanations_truncated": len(selected) > len(_expl_codes),
            "degraded": True, "model_trained": False,
            "note": "未训练模型, 仅按 criteria 因子过滤"}


@app.post("/api/ai/recommend_strategy")
def ai_recommend_strategy(params: Dict[str, Any], request: Request):
    """
    AI策略推荐API - 基于历史性能和市场条件的智能推荐
    
    参数：
        params: {
            'candidate_strategies': List[str],  # 候选策略列表（可选，默认使用所有可用策略）
            'market_condition': str,            # 市场条件（可选）：'bull', 'bear', 'sideways'
            'risk_preference': str,             # 风险偏好（可选）：'conservative', 'moderate', 'aggressive'
            'time_horizon': str,                # 投资周期（可选）：'short', 'medium', 'long'
        }
    返回：
        dict: {
            'recommended': 策略名,
            'confidence': 置信度(0-1),
            'reason': 推荐理由,
            'market_analysis': 市场分析,
            'strategy_scores': 各策略评分,
            'risk_metrics': 风险指标
        }
    """
    try:
        logger.info("开始AI策略推荐...")
        
        # 获取策略服务
        # 参数类型校验:字符串不得拆单字,枚举非法422
        _cs = params.get('candidate_strategies')
        if _cs is not None and (not isinstance(_cs, list) or len(_cs) > 50
                or any(not isinstance(x, str) or not x.strip() for x in _cs)):
            raise HTTPException(status_code=422, detail="candidate_strategies 须为字符串列表")
        if params.get('risk_preference', 'moderate') not in ('conservative','moderate','aggressive'):
            raise HTTPException(status_code=422, detail="risk_preference 非法")
        if params.get('market_condition', 'unknown') not in ('bull','bear','sideways','unknown'):
            raise HTTPException(status_code=422, detail="market_condition 非法")
        if params.get('time_horizon', 'medium') not in ('short','medium','long'):
            raise HTTPException(status_code=422, detail="time_horizon 非法")
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail={
                "status": "error", "recommended": None, "confidence": None,
                "degraded": True, "reason": "策略服务不可用，未推荐",
                "strategy_scores": {}, "risk_metrics": {}})
        
        # 获取候选策略列表
        candidate_strategies = params.get('candidate_strategies')
        _cand_truncated = False
        if candidate_strategies:
            if isinstance(candidate_strategies, (str, bytes)) or not isinstance(candidate_strategies, (list, tuple)):
                raise HTTPException(status_code=422, detail="candidate_strategies须为策略ID列表")
            _dedup = list(dict.fromkeys(str(c).strip() for c in candidate_strategies))
            _cand_truncated = len(_dedup) > 50
            candidate_strategies = _dedup[:50]
        if not candidate_strategies:
            # 如果没有指定候选策略，获取所有可用策略
            all_strategies = []
            try:
                # 从策略服务获取所有策略ID
                if hasattr(strategy_service, '_strategy_configs'):
                    _oid = _owner_id(request)
                    all_strategies = [v.strategy_id for v in strategy_service._strategy_configs.values()
                                      if strategy_service._config_visible(_oid, v)]
                logger.info(f"获取到 {len(all_strategies)} 个可用策略")
            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"获取策略列表失败: {e}")
                raise HTTPException(status_code=503, detail={
                    "status": "error", "recommended": None, "degraded": True,
                    "reason": "策略枚举失败，未推荐", "error": _safe_err(e)})
            if not all_strategies:
                return {"status": "empty", "recommended": None, "confidence": None,
                        "confidence_calibrated": False, "relative_score": None,
                        "degraded": True, "reason": "无候选策略，未推荐",
                        "market_analysis": {}, "strategy_scores": {},
                        "risk_metrics": {},
                        "recommendation_time": datetime.now().isoformat()}
            _cand_truncated = len(all_strategies) > 50
            candidate_strategies = all_strategies[:50]  # 迭代128: 默认候选同样封顶
        
        logger.info(f"候选策略: {candidate_strategies}")
        
        # 评估每个候选策略的性能
        _mark_compute_started(request)
        strategy_scores = {}
        strategy_evaluations = {}
        
        for strategy_id in candidate_strategies:
            try:
                evaluation = strategy_service.evaluate_strategy_performance(strategy_id, owner_id=_owner_id(request))  # R5 owner隔离
                if evaluation:
                    strategy_evaluations[strategy_id] = evaluation
                    
                    # 计算综合评分
                    perf_stats = evaluation.get('performance_stats', {}) or {}
                    avg_return = perf_stats.get('avg_total_return')
                    avg_sharpe = perf_stats.get('avg_sharpe_ratio')
                    avg_drawdown = perf_stats.get('avg_max_drawdown')
                    consistency = evaluation.get('consistency_score')
                    risk_adj_return = evaluation.get('risk_adjusted_return')
                    if any(v is None or isinstance(v, bool) or not isinstance(v, (int, float))
                           or not np.isfinite(float(v))
                           for v in (avg_return, avg_sharpe, avg_drawdown,
                                     consistency, risk_adj_return)):
                        strategy_scores[strategy_id] = {
                            'score': None, 'data_quality': 'insufficient_data',
                            'valid_counts': evaluation.get('valid_counts'),
                            'missing_counts': evaluation.get('missing_counts'),
                            'total_backtests': evaluation.get('total_backtests'),
                            'note': '关键指标缺失，不参与排名'}
                        continue
                    
                    # 综合评分公式（可调整权重）
                    _cl = lambda _v, _lo, _hi: max(_lo, min(_hi, float(_v)))
                    score = (
                        0.3 * _cl(avg_return, -1, 2) +
                        0.25 * _cl(avg_sharpe, -3, 3) +
                        0.2 * _cl(consistency, 0, 1) +
                        0.25 * _cl(risk_adj_return, -1, 2)
                    )
                    
                    # 考虑最大回撤的惩罚
                    if avg_drawdown > 0.3:  # 如果最大回撤超过30%
                        score *= 0.7
                    
                    strategy_scores[strategy_id] = {
                        'score': round(score, 4),
                        'avg_return': round(avg_return, 4),
                        'sharpe_ratio': round(avg_sharpe, 4),
                        'max_drawdown': round(avg_drawdown, 4),
                        'consistency': round(consistency, 4),
                        'risk_adjusted_return': round(risk_adj_return, 4),
                        'total_backtests': evaluation.get('total_backtests'),
                        'valid_counts': evaluation.get('valid_counts'),
                        'missing_counts': evaluation.get('missing_counts')
                    }
                    
                    logger.info(f"策略 {strategy_id} 评分: {score:.4f}")
                else:
                    # R5: 无历史不给假分,不参与排名
                    strategy_scores[strategy_id] = {
                        'score': None, 'data_quality': 'no_history',
                        'note': '无历史数据'}
            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"评估策略 {strategy_id} 失败: {e}")
                strategy_scores[strategy_id] = {
                    'score': None, 'data_quality': 'error',
                    'error': _safe_err(e)}
        
        # 根据风险偏好调整评分
        risk_preference = params.get('risk_preference', 'moderate')
        if risk_preference == 'conservative':
            # 保守型：更看重稳定性和低回撤
            for strategy_id, scores in strategy_scores.items():
                if scores.get('score') is not None and 'max_drawdown' in scores and scores['max_drawdown'] < 0.15:
                    scores['score'] *= 1.2
                elif scores.get('score') is not None and 'max_drawdown' in scores and scores['max_drawdown'] > 0.25:
                    scores['score'] *= 0.7
        elif risk_preference == 'aggressive':
            # 激进型：更看重收益
            for strategy_id, scores in strategy_scores.items():
                if scores.get('score') is not None and 'avg_return' in scores and scores['avg_return'] > 0.2:
                    scores['score'] *= 1.2
                elif scores.get('score') is not None and 'avg_return' in scores and scores['avg_return'] < 0.1:
                    scores['score'] *= 0.8
        
        # R5: 只在真实评估过的策略中排名;全无历史/失败不推荐
        _scored = {k: v for k, v in strategy_scores.items()
                   if v.get('score') is not None}
        if not _scored:
            return {"status": "degraded", "recommended": None, "confidence": None,
                    "confidence_calibrated": False, "relative_score": None, "degraded": True,
                    "reason": "无任一候选策略有真实历史评估，未推荐",
                    "market_analysis": {}, "strategy_scores": strategy_scores,
                    "risk_metrics": {},
                    "recommendation_time": datetime.now().isoformat()}
        if True:
            # 按评分排序
            sorted_strategies = sorted(
                _scored.items(),
                key=lambda x: x[1].get('score', 0),
                reverse=True
            )
            
            recommended = sorted_strategies[0][0]
            recommended_score = sorted_strategies[0][1].get('score', 0)
            
            # 计算置信度
            max_score = max(s.get('score', 0) for s in _scored.values())
            min_score = min(s.get('score', 0) for s in _scored.values())
            score_range = max_score - min_score
            
            # 相对分差不是校准概率:胜者恒1.0冒充置信度,改相对分
            relative_score = ((recommended_score - min_score) / score_range if score_range > 0 else None)
            confidence = None
            
            # 生成推荐理由
            top_scores = sorted_strategies[:3]
            reason_parts = []
            reason_parts.append(f"基于 {len(candidate_strategies)} 个候选策略的综合评估")
            
            if recommended_score > 0.8:
                reason_parts.append(f"策略 {recommended} 表现优异，综合评分 {recommended_score:.2f}")
            elif recommended_score > 0.6:
                reason_parts.append(f"策略 {recommended} 表现良好，综合评分 {recommended_score:.2f}")
            else:
                reason_parts.append(f"策略 {recommended} 相对较优，综合评分 {recommended_score:.2f}")
            
            # 添加关键指标
            rec_metrics = strategy_scores[recommended]
            if 'avg_return' in rec_metrics:
                reason_parts.append(f"平均收益率 {rec_metrics['avg_return']*100:.2f}%")
            if 'sharpe_ratio' in rec_metrics:
                reason_parts.append(f"夏普比率 {rec_metrics['sharpe_ratio']:.2f}")
            if 'max_drawdown' in rec_metrics:
                reason_parts.append(f"最大回撤 {rec_metrics['max_drawdown']*100:.2f}%")
            
            reason = "，".join(reason_parts) + "。"
            
            logger.info(f"推荐策略: {recommended}, 相对分: {relative_score}")
        
        # 市场分析（简化版）
        market_condition = params.get('market_condition', 'unknown')
        market_analysis = {
            'condition': market_condition,
            'source': 'user_input', 'verified': False,
            'timestamp': datetime.now().isoformat(),
            'used_in_scoring': False, 'note': '市场条件为用户输入，未经验证且不参与评分'
        }
        
        # 风险指标
        risk_metrics = {}
        if recommended in strategy_evaluations:
            eval_data = strategy_evaluations[recommended]
            perf_stats = eval_data.get('performance_stats', {})
            risk_metrics = {
                'max_drawdown': perf_stats.get('avg_max_drawdown'),
                'volatility': perf_stats.get('std_total_return'),
                'consistency': eval_data.get('consistency_score')
            }
        
        _failed_n = len(strategy_scores) - len(_scored)
        return {
            "status": "partial" if (_failed_n or _cand_truncated) else "ok",
            "degraded": bool(_failed_n or _cand_truncated),
            "time_horizon": params.get('time_horizon', 'medium'),
            "time_horizon_used_in_scoring": False,
            "scored_count": len(_scored), "failed_count": _failed_n,
            "candidates_truncated": _cand_truncated,
            "recommended": recommended,
            "confidence": None, "confidence_calibrated": False,
            "relative_score": (round(relative_score, 2) if relative_score is not None else None),
            "reason": reason,
            "market_analysis": market_analysis,
            "strategy_scores": strategy_scores,
            "risk_metrics": risk_metrics,
            "recommendation_time": datetime.now().isoformat()
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"AI策略推荐失败: {e}")
        raise HTTPException(status_code=500, detail={
            "status": "error", "recommended": None, "confidence": None,
            "confidence_calibrated": False, "relative_score": None,
            "degraded": True, "reason": "推荐过程出错，未推荐",
            "market_analysis": {}, "strategy_scores": {},
            "risk_metrics": {}, "error": _safe_err(e)})


@app.post("/api/ai/optimize_params")
def ai_optimize_params(params: Dict[str, Any], request: Request = None):
    """
    AI参数优化API
    参数：
        params: {
            'strategy': str,           # 策略名
            'param_space': Dict,       # 参数空间（如{'fast': [5,10,20], 'slow': [20,50,100]}）
            'data': List[Dict],        # 股票K线数据（必需，用于真实回测评分）
            'signal_func': str,        # 信号生成函数名（可选，默认根据strategy推断）
            'price_col': str,          # 价格列名，默认'close'
            'initial_capital': float,  # 初始资金，默认100000
        }
    返回：
        dict: {'best_params': 最优参数, 'best_score': 最优分数, 'history': 优化过程}
    """
    try:
        from itertools import product

        strategy = params.get('strategy', 'default')
        param_space = params.get('param_space', {'fast': [5, 10], 'slow': [20, 50]})
        stock_data = params.get('data', [])

        if not stock_data:
            raise HTTPException(status_code=400,
                detail="参数优化需要提供股票K线数据(data字段)，无法使用模拟数据")

        if UnifiedBacktestEngine is None:
            raise HTTPException(status_code=503, detail="回测引擎不可用，无法执行参数优化")

        if _rows_exceeds(stock_data):
            raise HTTPException(status_code=413, detail="data rows > 200000")
        if _cols_exceeds(stock_data):
            raise HTTPException(status_code=413, detail="data cols > 200")
        df = pd.DataFrame(stock_data)
        required_cols = ['close']
        missing_cols = [c for c in required_cols if c not in df.columns]
        if missing_cols:
            raise HTTPException(status_code=400, detail=f"数据缺少必需列: {missing_cols}")

        initial_capital = _api_num(params, 'initial_capital', 100000, lo=0, lo_exclusive=True)
        signal_func_name = params.get('signal_func', strategy)

        if (not isinstance(param_space, dict) or not param_space
                or len(param_space) > 20
                or any(not isinstance(v, (list, tuple)) or not v
                       for v in param_space.values())):
            raise HTTPException(status_code=400, detail="param_space 必须是非空 dict(键≤20)且每项为非空列表")
        param_names = list(param_space.keys())
        param_values = [param_space[k] for k in param_names]

        best_score = float('-inf')
        best_params = {}
        optimization_history = []

        total_combinations = 1
        for v in param_values:
            total_combinations *= len(v)
            if total_combinations > 10000:  # 提前break防大整数DoS
                raise HTTPException(status_code=413, detail="参数组合数超过上限 10000")
        _work = len(df) * total_combinations
        if _work > 20_000_000:
            raise HTTPException(status_code=413,
                detail=f"参数优化工作量超预算: rows={len(df)} combinations={total_combinations} product={_work} cap=20000000")
        logger.info(f"AI参数优化开始: 策略={strategy}, 参数组合数={total_combinations}")
        # 配额已按组合数预扣(中间件); 计算启动后失败不退款
        _mark_compute_started(request)

        for idx, param_combo in enumerate(product(*param_values)):
            current_params = dict(zip(param_names, param_combo))

            try:
                signal_df = df.copy()
                signal_df = _generate_strategy_signals(
                    signal_df, strategy, current_params, signal_func_name
                )

                engine = UnifiedBacktestEngine(
                    backtest_level=BacktestLevel.PROFESSIONAL if BacktestLevel else None,
                    use_vectorized_engine=True,
                    auto_select_engine=True
                )

                result = engine.run_backtest(
                    data=signal_df,
                    signal_col='signal',
                    price_col=price_col,
                    initial_capital=initial_capital,
                    commission_pct=None,  # CostModel defaults
                    slippage_pct=None
                )

                if not isinstance(result, dict) or result.get('error'):
                    raise ValueError("回测无有效结果")
                score = result.get('sharpe_ratio')
                if score is None or isinstance(score, bool) or not np.isfinite(float(score)):
                    # 不回退total_return与他人sharpe跨口径比大小;缺分组合剔除
                    raise ValueError("回测sharpe缺失/非有限,缺分不换指标选最优")

                logger.debug(f"  组合 {idx+1}/{total_combinations}: {current_params} → score={score:.4f}")

            except Exception as combo_error:
                logger.warning(f"  组合 {idx+1}/{total_combinations}: {current_params} → 回测失败: {combo_error}")
                score = float('-inf')

            optimization_history.append({
                'params': current_params,
                # 失败组合 score=null, 不写 -Infinity (非法 JSON)
                'score': float(score) if np.isfinite(float(score)) else None
            })

            if score > best_score and not (isinstance(score, float) and np.isnan(score)):
                best_score = score
                best_params = current_params

        optimization_history.sort(key=lambda x: x['score'] if x['score'] is not None else float('-inf'), reverse=True)

        if best_score == float('-inf'):
            # 全失败: best_params=null, 不编造首组参数冒充最优
            raise HTTPException(status_code=422,
                detail="所有参数组合回测均失败，请检查数据和策略配置")

        logger.info(f"AI参数优化完成: 策略={strategy}, 最优参数={best_params}, 最优分数={best_score:.4f}")
        _failed = sum(1 for h in optimization_history if h['score'] is None)
        return _json_safe({
            "result": "success" if _failed == 0 else "partial",
            "degraded": bool(_failed),
            "total_combinations": total_combinations,
            "failed_count": _failed,
            "best_params": best_params,
            "best_score": float(best_score),
            "score_metric": "sharpe_ratio",
            "history": optimization_history[:10],
            "history_truncated": len(optimization_history) > 10,
        })

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"参数优化失败: {e}")
        raise HTTPException(status_code=500, detail=_safe_err(e))


def _generate_strategy_signals(
    df: pd.DataFrame,
    strategy: str,
    params: Dict[str, Any],
    signal_func_name: str
) -> pd.DataFrame:
    """根据策略和参数生成交易信号"""
    df = df.copy()
    df['signal'] = 0

    def _pos_int(name, default):
        v = params.get(name, default)
        if isinstance(v, bool) or int(v) != v or int(v) <= 0:
            raise ValueError(f"参数 {name} 须为正整数: {v!r}")
        return int(v)
    def _finite(name, default):
        _raw = params.get(name, default)
        if isinstance(_raw, bool) or not isinstance(_raw, (int, float)):
            raise ValueError(f"参数 {name} 须为有限数值")
        v = float(_raw)
        if not np.isfinite(v):
            raise ValueError(f"参数 {name} 须为有限数")
        return v

    _alias = {'ma': 'ma', 'ma_crossover': 'ma', 'moving_average': 'ma', '均线': 'ma', '双均线': 'ma',
              'macd': 'macd', 'rsi': 'rsi', 'bb': 'bb', 'bollinger': 'bb', '布林': 'bb', '布林带': 'bb'}
    _key = _alias.get(str(strategy).strip().lower())
    if _key is None:
        raise ValueError(f"未知策略: {strategy}")
    if signal_func_name and str(signal_func_name).strip().lower() not in (str(strategy).strip().lower(), _key):
        raise ValueError("signal_func 与 strategy 身份不一致")
    strategy_lower = _key
    _allowed = {'ma': {'fast','slow'}, 'macd': {'fast','slow','signal'},
                'rsi': {'period','oversold','overbought'}, 'bb': {'period','std_dev'}}[_key]
    _unknown = set(params) - _allowed
    if _unknown:
        raise ValueError(f"未知/拼写参数拒绝假应用: {sorted(_unknown)} (允许 {sorted(_allowed)})")

    if strategy_lower == 'ma':
        fast = _pos_int('fast', 5)
        slow = _pos_int('slow', 20)
        if fast >= slow:
            raise ValueError("fast 须小于 slow")
        df['ma_fast'] = df['close'].rolling(window=fast).mean()
        df['ma_slow'] = df['close'].rolling(window=slow).mean()
        df.loc[df['ma_fast'] > df['ma_slow'], 'signal'] = 1
        df.loc[df['ma_fast'] < df['ma_slow'], 'signal'] = -1

    elif strategy_lower == 'macd':
        fast = _pos_int('fast', 12)
        slow = _pos_int('slow', 26)
        if fast >= slow:
            raise ValueError("fast 须小于 slow")
        signal_period = _pos_int('signal', 9)
        ema_fast = df['close'].ewm(span=fast, adjust=False).mean()
        ema_slow = df['close'].ewm(span=slow, adjust=False).mean()
        df['macd_line'] = ema_fast - ema_slow
        df['macd_signal'] = df['macd_line'].ewm(span=signal_period, adjust=False).mean()
        df.loc[df['macd_line'] > df['macd_signal'], 'signal'] = 1
        df.loc[df['macd_line'] < df['macd_signal'], 'signal'] = -1

    elif strategy_lower == 'rsi':
        period = _pos_int('period', 14)
        oversold = _finite('oversold', 30)
        overbought = _finite('overbought', 70)
        if not (0 <= oversold < overbought <= 100):
            raise ValueError("须 0<=oversold<overbought<=100")
        delta = df['close'].diff()
        gain = delta.where(delta > 0, 0.0)
        loss = -delta.where(delta < 0, 0.0)
        avg_gain = gain.rolling(window=period).mean()
        avg_loss = loss.rolling(window=period).mean()
        rs = avg_gain / avg_loss.replace(0, np.nan)
        df['rsi'] = 100 - (100 / (1 + rs))
        df.loc[df['rsi'] < oversold, 'signal'] = 1
        df.loc[df['rsi'] > overbought, 'signal'] = -1

    elif strategy_lower == 'bb':
        period = _pos_int('period', 20)
        std_dev = _finite('std_dev', 2)
        if std_dev <= 0:
            raise ValueError("std_dev 须为正")
        df['bb_mid'] = df['close'].rolling(window=period).mean()
        bb_std = df['close'].rolling(window=period).std()
        df['bb_upper'] = df['bb_mid'] + std_dev * bb_std
        df['bb_lower'] = df['bb_mid'] - std_dev * bb_std
        df.loc[df['close'] < df['bb_lower'], 'signal'] = 1
        df.loc[df['close'] > df['bb_upper'], 'signal'] = -1

    else:
        # 未知策略不得静默冒充双均线优化出最优参数
        raise ValueError(f"未知策略: {strategy}")

    df['signal'] = df['signal'].fillna(0)
    return df


@app.post("/api/ai/diagnosis")
def ai_diagnosis(params: Dict[str, Any]):
    """
    AI智能诊断API
    参数：
        params: {
            'result': Dict,    # 策略回测/分析结果
            'context': Dict    # 其他上下文信息（可选）
        }
    返回：
        dict: {'diagnosis': 诊断结论, 'suggestion': 改进建议}
    """
    try:
        result = params.get('result', {})
        context = params.get('context', {})
        _known = ('total_return', 'sharpe_ratio', 'max_drawdown', 'win_rate', 'volatility')
        if not isinstance(result, dict) or not any(
                isinstance(result.get(k), (int, float)) and not isinstance(result.get(k), bool)
                and np.isfinite(float(result[k])) for k in _known):
            # 空结果旧版诊断为"各项指标正常"假成功
            raise HTTPException(status_code=400, detail="result 须含至少一项有限数值指标")

        diagnosis_list = []
        suggestion_list = []

        # 缺失指标未评估,不默认0冒充"回撤控制良好/胜率偏低"等结论
        def _num(k):
            v = result.get(k)
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and np.isfinite(float(v)) else None
        total_return, sharpe_ratio, max_drawdown, win_rate, volatility = (_num(k) for k in _known)
        # 单位统一为百分数:小数口径(abs<=2)乘100;win_rate百分数(>1)除100,超界未评估
        def _pct(v):
            return None if v is None else (v * 100 if abs(v) <= 2 else v)
        total_return, max_drawdown, volatility = _pct(total_return), _pct(max_drawdown), _pct(volatility)
        if win_rate is not None:
            win_rate = win_rate / 100 if 1 < win_rate <= 100 else (win_rate if 0 <= win_rate <= 1 else None)
        _missing = [k for k in _known if _num(k) is None]

        if total_return is not None and total_return < 0:
            diagnosis_list.append("策略当前处于亏损状态")
            suggestion_list.append("建议检查入场时机和止损设置")
        elif total_return is not None and total_return > 0 and total_return < 5:
            diagnosis_list.append("策略收益较低")
            suggestion_list.append("可尝试调整仓位或增加趋势跟踪")

        if sharpe_ratio is not None and sharpe_ratio < 0.5:
            diagnosis_list.append("夏普比率过低，风险调整收益不佳")
            suggestion_list.append("建议优化止损止盈策略")
        elif sharpe_ratio is not None and sharpe_ratio > 1.5:
            diagnosis_list.append("夏普比率优秀")
            suggestion_list.append("当前策略表现良好，可考虑适度放大仓位")

        if max_drawdown is not None and abs(max_drawdown) > 20:
            diagnosis_list.append(f"最大回撤过大 ({abs(max_drawdown):.1f}%)")
            suggestion_list.append("建议收紧止损，设置最大回撤限制")
        elif max_drawdown is not None and abs(max_drawdown) < 5:
            diagnosis_list.append("回撤控制良好")
            suggestion_list.append("风险控制得当")

        if win_rate is not None and win_rate < 0.4:
            diagnosis_list.append(f"胜率偏低 ({win_rate*100:.1f}%)")
            suggestion_list.append("建议优化选股逻辑或调整止盈策略")
        elif win_rate is not None and win_rate > 0.6:
            diagnosis_list.append(f"胜率良好 ({win_rate*100:.1f}%)")
            suggestion_list.append("当前策略胜率较高")

        if volatility is not None and volatility > 30:
            diagnosis_list.append("波动率较高")
            suggestion_list.append("可考虑增加对冲策略降低波动")

        if not diagnosis_list:
            diagnosis_list.append("已提供指标未触发异常阈值" if not _missing else "已提供指标未触发异常阈值,其余未评估")
            suggestion_list.append("可继续当前策略运行" if not _missing else "补齐缺失指标后再评估")

        diagnosis = "; ".join(diagnosis_list)
        suggestion = "; ".join(suggestion_list[:3])

        logger.info(f"AI诊断完成: 诊断={diagnosis[:50]}...")
        return {"diagnosis": diagnosis, "suggestion": suggestion, "not_assessed": _missing, "degraded": bool(_missing)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"AI诊断失败: {e}")
        raise HTTPException(status_code=500, detail="诊断过程出错，请检查输入参数")

# ===========================================
# 性能监控API
# ===========================================

@app.get("/api/strategy/performance/metrics")
def get_strategy_performance_metrics():
    """
    获取策略服务性能监控指标
    
    返回：
        dict: {
            'system_metrics': 系统资源指标（CPU、内存等）,
            'task_metrics': 任务执行统计,
            'plugin_metrics': 插件使用统计,
            'concurrency_metrics': 并发控制指标,
            'cache_metrics': 缓存统计,
            'threshold_checks': 性能阈值检查结果,
            'timestamp': 时间戳
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        metrics = strategy_service.get_performance_metrics()
        if not isinstance(metrics, dict) or not metrics or metrics.get('error') or metrics.get('errors'):
            raise HTTPException(status_code=503, detail="性能指标不可用")
        _sb = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool
        _bad = (_sb(metrics.get('degraded')) or _sb(metrics.get('partial'))
                or ('success' in metrics and not _sb(metrics.get('success'), default=True))
                or ('ok' in metrics and not _sb(metrics.get('ok'), default=True))
                or str(metrics.get('status') or '').strip().lower() in ('degraded', 'error', 'failed', 'partial'))
        return {'status': 'degraded' if _bad else 'success', 'data': metrics, 'degraded': bool(_bad)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取性能指标失败: {e}")
        raise HTTPException(status_code=500, detail="获取性能指标失败")


@app.get("/api/strategy/performance/report")
def get_strategy_performance_report():
    """
    获取策略服务性能报告
    
    返回：
        dict: {
            'overall_score': 总体评分,
            'component_scores': 各组件评分,
            'performance_grade': 性能等级,
            'metrics': 详细指标,
            'recommendations': 优化建议,
            'report_time': 报告时间
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        report = strategy_service.get_performance_report()
        if not isinstance(report, dict) or not report or report.get('error') or report.get('errors'):
            raise HTTPException(status_code=503, detail="性能报告不可用")
        _sb = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool
        _bad = (_sb(report.get('degraded')) or _sb(report.get('partial'))
                or ('success' in report and not _sb(report.get('success'), default=True))
                or ('ok' in report and not _sb(report.get('ok'), default=True))
                or str(report.get('status') or '').strip().lower() in ('degraded', 'error', 'failed', 'partial'))
        return {'status': 'degraded' if _bad else 'success', 'data': report, 'degraded': bool(_bad)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取性能报告失败: {e}")
        raise HTTPException(status_code=500, detail="获取性能报告失败")


@app.get("/api/strategy/performance/health")
def get_strategy_health_status():
    """
    获取策略服务健康状态
    
    返回：
        dict: {
            'status': 健康状态,
            'threshold_checks': 阈值检查结果,
            'warnings': 警告列表,
            'alerts': 告警列表
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        metrics = strategy_service.get_performance_metrics()
        if not isinstance(metrics, dict) or metrics.get('error'):
            raise HTTPException(status_code=503, detail="健康状态不可用")
        threshold_checks = metrics.get('threshold_checks', {}) or {}
        _st = threshold_checks.get('status', 'unknown')
        if _st not in ('healthy','ok','warning','critical','degraded'):
            raise HTTPException(status_code=503, detail=f"健康状态未评估: {_st!r}")  # iter178 任意字符串不放行
        return {
            'status': _st,
            'threshold_checks': threshold_checks,
            'warnings': threshold_checks.get('warnings', []),
            'alerts': threshold_checks.get('alerts', []),
            'timestamp': datetime.now().isoformat()
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取健康状态失败: {e}")
        raise HTTPException(status_code=500, detail="获取健康状态失败")

# ===========================================
# 策略模板管理API
# ===========================================

@app.get("/api/strategy/templates")
def get_strategy_templates(
    request: Request,
    category: Optional[str] = Query(default=None, description="模板分类"),
    tags: Optional[str] = Query(default=None, description="标签，多个标签用逗号分隔"),
    limit: int = Query(default=100, ge=1, le=100, description="每页数量上限100"),
    offset: int = Query(default=0, ge=0, description="偏移量")
):
    """
    获取策略模板列表
    
    参数：
        category: 模板分类（可选）
        tags: 标签（可选）
    
    返回：
        List[Dict]: 策略模板列表
    
    示例：
        GET /api/strategy/templates
        GET /api/strategy/templates?category=trend
        GET /api/strategy/templates?tags=经典,趋势
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        # 获取模板(category+tags 取交集,不静默忽略 tags)
        _tag_list = _parse_tags(tags) if tags else None
        if category:
            templates = strategy_service.get_templates_by_category(category, owner_id=_owner_id(request))
            if _tag_list:
                templates = [t for t in templates
                             if set(_tag_list).issubset(set(getattr(t, 'tags', None) or []))]
        elif _tag_list:
            templates = strategy_service.get_templates_by_tags(_tag_list, owner_id=_owner_id(request))
        else:
            templates = strategy_service.get_all_templates(owner_id=_owner_id(request))
        templates, total = _page_slice(templates, limit, offset)
        result = []
        for template in templates:
            result.append({
                'template_id': template.template_id,
                'name': template.name,
                'description': template.description,
                'plugin_type': template.plugin_type,
                'default_parameters': template.default_parameters,
                'parameter_descriptions': template.parameter_descriptions,
                'tags': template.tags,
                'category': template.category,
                'is_builtin': template.is_builtin,
                'created_at': template.created_at.isoformat(),
                'updated_at': template.updated_at.isoformat()
            })
        
        return {
            'status': 'success',
            'data': result,
            'count': len(result),
            'total': total
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取策略模板失败: {e}")
        raise HTTPException(status_code=500, detail="获取策略模板失败")


@app.get("/api/strategy/templates/{template_id}")
def get_strategy_template(template_id: str, request: Request):
    """
    获取指定策略模板
    
    参数：
        template_id: 模板ID
    
    返回：
        Dict: 策略模板详情
    
    示例：
        GET /api/strategy/templates/ma_crossover
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        template = strategy_service.get_template(template_id, owner_id=_owner_id(request))
        if not template:
            raise HTTPException(status_code=404, detail=f"模板 {template_id} 不存在")
        
        return {
            'status': 'success',
            'data': {
                'template_id': template.template_id,
                'name': template.name,
                'description': template.description,
                'plugin_type': template.plugin_type,
                'default_parameters': template.default_parameters,
                'parameter_descriptions': template.parameter_descriptions,
                'tags': template.tags,
                'category': template.category,
                'is_builtin': template.is_builtin,
                'created_at': template.created_at.isoformat(),
                'updated_at': template.updated_at.isoformat()
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取策略模板失败: {e}")
        raise HTTPException(status_code=500, detail="获取策略模板失败")


@app.post("/api/strategy/templates")
def create_strategy_template(params: Dict[str, Any], request: Request):
    """
    创建策略模板
    
    参数：
        params: {
            'template_id': str,           # 模板ID
            'name': str,                  # 模板名称
            'description': str,            # 模板描述
            'plugin_type': str,           # 插件类型
            'default_parameters': Dict,     # 默认参数
            'parameter_descriptions': Dict, # 参数描述
            'tags': List[str],            # 标签
            'category': str               # 分类
        }
    
    返回：
        dict: 创建结果
    
    示例：
        POST /api/strategy/templates
        {
            "template_id": "my_template",
            "name": "我的模板",
            "description": "自定义策略模板",
            "plugin_type": "factorweave",
            "default_parameters": {"fast_period": 10},
            "tags": ["自定义"],
            "category": "custom"
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        from core.services.strategy_service import StrategyTemplate
        
        template = StrategyTemplate(
            template_id=params.get('template_id', ''),
            name=params.get('name', '未命名模板'),
            description=params.get('description', ''),
            plugin_type=params.get('plugin_type', 'factorweave'),
            default_parameters=params.get('default_parameters', {}),
            parameter_descriptions=params.get('parameter_descriptions', {}),
            tags=params.get('tags', []),
            category=params.get('category', 'general'),
            is_builtin=False
        )
        
        success = strategy_service.create_template(template, owner_id=_owner_id(request))
        
        if success:
            return {
                'status': 'success',
                'message': f'模板 {template.name} 创建成功',
                'template_id': template.template_id
            }
        else:
            return {
                'status': 'error',
                'message': '模板创建失败，可能已存在'
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"创建策略模板失败: {e}")
        raise HTTPException(status_code=500, detail="创建策略模板失败")


@app.put("/api/strategy/templates/{template_id}")
def update_strategy_template(template_id: str, params: Dict[str, Any], request: Request):
    """
    更新策略模板
    
    参数：
        template_id: 模板ID
        params: 更新的模板数据
    
    返回：
        dict: 更新结果
    
    示例：
        PUT /api/strategy/templates/my_template
        {
            "name": "更新的模板名称",
            "description": "更新的描述"
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        # 获取现有模板
        existing_template = strategy_service.get_template(template_id, owner_id=_owner_id(request))
        if not existing_template:
            raise HTTPException(status_code=404, detail=f"模板 {template_id} 不存在")
        
        # 更新模板
        from core.services.strategy_service import StrategyTemplate
        
        updated_template = StrategyTemplate(
            template_id=template_id,
            name=params.get('name', existing_template.name),
            description=params.get('description', existing_template.description),
            plugin_type=params.get('plugin_type', existing_template.plugin_type),
            default_parameters=params.get('default_parameters', existing_template.default_parameters),
            parameter_descriptions=params.get('parameter_descriptions', existing_template.parameter_descriptions),
            tags=params.get('tags', existing_template.tags),
            category=params.get('category', existing_template.category),
            is_builtin=existing_template.is_builtin,
            created_at=existing_template.created_at,
            updated_at=datetime.now()
        )
        
        success = strategy_service.update_template(template_id, updated_template, owner_id=_owner_id(request))
        
        if success:
            return {
                'status': 'success',
                'message': f'模板 {updated_template.name} 更新成功'
            }
        else:
            return {
                'status': 'error',
                'message': '模板更新失败'
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新策略模板失败: {e}")
        raise HTTPException(status_code=500, detail="更新策略模板失败")


@app.delete("/api/strategy/templates/{template_id}")
def delete_strategy_template(template_id: str, request: Request):
    """
    删除策略模板
    
    参数：
        template_id: 模板ID
    
    返回：
        dict: 删除结果
    
    示例：
        DELETE /api/strategy/templates/my_template
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        success = strategy_service.delete_template(template_id, owner_id=_owner_id(request))
        
        if success:
            return {
                'status': 'success',
                'message': f'模板 {template_id} 删除成功'
            }
        else:
            return {
                'status': 'error',
                'message': '模板删除失败，可能不存在或是内置模板'
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"删除策略模板失败: {e}")
        raise HTTPException(status_code=500, detail="删除策略模板失败")


@app.post("/api/strategy/templates/{template_id}/apply")
def apply_strategy_template(template_id: str, params: Dict[str, Any], request: Request):
    """
    应用模板创建策略配置
    
    参数：
        template_id: 模板ID
        params: {
            'strategy_id': str  # 可选，指定策略ID
        }
    
    返回：
        dict: 创建的策略配置
    
    示例：
        POST /api/strategy/templates/ma_crossover/apply
        {
            "strategy_id": "my_ma_strategy"
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        strategy_id = params.get('strategy_id')
        config = strategy_service.apply_template(template_id, strategy_id, owner_id=_owner_id(request))
        
        if config:
            # 保存策略配置
            success = strategy_service.create_strategy_config(
                config.strategy_id, config.plugin_type, config.parameters, config.metadata,
                owner_id=_owner_id(request))
            # R5: apply只构造不注册;撞已有ID不得假成功(他人配置冒充)
            
            if success:
                return {
                    'status': 'success',
                    'message': f'基于模板创建策略成功',
                    'strategy_id': config.strategy_id,
                    'config': {
                        'strategy_id': config.strategy_id,
                        'plugin_type': config.plugin_type,
                        'parameters': config.parameters,
                        'metadata': config.metadata
                    }
                }
            else:
                return {
                    'status': 'error',
                    'message': '策略配置保存失败'
                }
        else:
            return {
                'status': 'error',
                'message': f'模板 {template_id} 不存在或应用失败'
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"应用策略模板失败: {e}")
        raise HTTPException(status_code=500, detail="应用策略模板失败")


# ===========================================
# 策略分组和标签管理API
# ===========================================

@app.get("/api/strategy/groups")
def get_strategy_groups(request: Request, limit: int = Query(default=100, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    """
    获取所有策略分组
    
    返回：
        List[Dict]: 策略分组列表
    
    示例：
        GET /api/strategy/groups
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        groups = strategy_service.get_all_groups(owner_id=_owner_id(request))
        groups, total = _page_slice(groups, limit, offset)
        result = []
        for group in groups:
            result.append({
                'group_id': group.group_id,
                'name': group.name,
                'description': group.description,
                'color': group.color,
                'icon': group.icon,
                'is_builtin': group.is_builtin,
                'created_at': group.created_at.isoformat()
            })
        
        return {
            'status': 'success',
            'data': result,
            'count': len(result),
            'total': total
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取策略分组失败: {e}")
        raise HTTPException(status_code=500, detail="获取策略分组失败")


@app.get("/api/strategy/groups/{group_id}")
def get_strategy_group(group_id: str, request: Request):
    """
    获取指定策略分组
    
    参数：
        group_id: 分组ID
    
    返回：
        Dict: 策略分组详情
    
    示例：
        GET /api/strategy/groups/trend
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        group = strategy_service.get_group(group_id, owner_id=_owner_id(request))
        if not group:
            raise HTTPException(status_code=404, detail=f"分组 {group_id} 不存在")
        
        return {
            'status': 'success',
            'data': {
                'group_id': group.group_id,
                'name': group.name,
                'description': group.description,
                'color': group.color,
                'icon': group.icon,
                'is_builtin': group.is_builtin,
                'created_at': group.created_at.isoformat()
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取策略分组失败: {e}")
        raise HTTPException(status_code=500, detail="获取策略分组失败")


@app.get("/api/strategy/groups/{group_id}/strategies")
def get_strategies_by_group(group_id: str, request: Request, limit: int = Query(default=100, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    """
    获取指定分组下的所有策略
    
    参数：
        group_id: 分组ID
    
    返回：
        List[Dict]: 策略列表
    
    示例：
        GET /api/strategy/groups/trend/strategies
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        strategies = strategy_service.get_strategies_by_group(group_id, owner_id=_owner_id(request))
        strategies, total = _page_slice(strategies, limit, offset)
        result = []
        for strategy in strategies:
            result.append({
                'strategy_id': strategy.strategy_id,
                'plugin_type': strategy.plugin_type,
                'parameters': strategy.parameters,
                'enabled': strategy.enabled,
                'group': strategy.group,
                'tags': strategy.tags,
                'created_at': strategy.created_at.isoformat(),
                'updated_at': strategy.updated_at.isoformat()
            })
        
        return {
            'status': 'success',
            'data': result,
            'count': len(result),
            'total': total
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取分组策略失败: {e}")
        raise HTTPException(status_code=500, detail="获取分组策略失败")


@app.post("/api/strategy/groups")
def create_strategy_group(params: Dict[str, Any], request: Request):
    """
    创建策略分组
    
    参数：
        params: {
            'group_id': str,    # 分组ID
            'name': str,         # 分组名称
            'description': str,   # 分组描述
            'color': str,        # 分组颜色
            'icon': str          # 分组图标
        }
    
    返回：
        dict: 创建结果
    
    示例：
        POST /api/strategy/groups
        {
            "group_id": "my_group",
            "name": "我的分组",
            "description": "自定义分组",
            "color": "#FF5733"
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        from core.services.strategy_service import StrategyGroup
        
        group = StrategyGroup(
            group_id=params.get('group_id', ''),
            name=params.get('name', '未命名分组'),
            description=params.get('description', ''),
            color=params.get('color', '#3B82F6'),
            icon=params.get('icon'),
            is_builtin=False
        )
        
        success = strategy_service.create_group(group, owner_id=_owner_id(request))
        
        if success:
            return {
                'status': 'success',
                'message': f'分组 {group.name} 创建成功',
                'group_id': group.group_id
            }
        else:
            return {
                'status': 'error',
                'message': '分组创建失败，可能已存在'
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"创建策略分组失败: {e}")
        raise HTTPException(status_code=500, detail="创建策略分组失败")


@app.put("/api/strategy/groups/{group_id}")
def update_strategy_group(group_id: str, params: Dict[str, Any], request: Request):
    """
    更新策略分组
    
    参数：
        group_id: 分组ID
        params: 更新的分组数据
    
    返回：
        dict: 更新结果
    
    示例：
        PUT /api/strategy/groups/my_group
        {
            "name": "更新的分组名称",
            "description": "更新的描述"
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        # 获取现有分组
        existing_group = strategy_service.get_group(group_id, owner_id=_owner_id(request))
        if not existing_group:
            raise HTTPException(status_code=404, detail=f"分组 {group_id} 不存在")
        
        # 更新分组
        from core.services.strategy_service import StrategyGroup
        
        updated_group = StrategyGroup(
            group_id=group_id,
            name=params.get('name', existing_group.name),
            description=params.get('description', existing_group.description),
            color=params.get('color', existing_group.color),
            icon=params.get('icon', existing_group.icon),
            is_builtin=existing_group.is_builtin,
            created_at=existing_group.created_at
        )
        
        success = strategy_service.update_group(group_id, updated_group, owner_id=_owner_id(request))
        
        if success:
            return {
                'status': 'success',
                'message': f'分组 {updated_group.name} 更新成功'
            }
        else:
            return {
                'status': 'error',
                'message': '分组更新失败，可能是内置分组'
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新策略分组失败: {e}")
        raise HTTPException(status_code=500, detail="更新策略分组失败")


@app.delete("/api/strategy/groups/{group_id}")
def delete_strategy_group(group_id: str, request: Request):
    """
    删除策略分组
    
    参数：
        group_id: 分组ID
    
    返回：
        dict: 删除结果
    
    示例：
        DELETE /api/strategy/groups/my_group
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        success = strategy_service.delete_group(group_id, owner_id=_owner_id(request))
        
        if success:
            return {
                'status': 'success',
                'message': f'分组 {group_id} 删除成功'
            }
        else:
            return {
                'status': 'error',
                'message': '分组删除失败，可能不存在或是内置分组'
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"删除策略分组失败: {e}")
        raise HTTPException(status_code=500, detail="删除策略分组失败")


@app.post("/api/strategy/{strategy_id:(?!batch$)[^/]+}/group")
def assign_strategy_to_group(strategy_id: str, params: Dict[str, Any], request: Request):
    """
    将策略分配到分组
    
    参数：
        strategy_id: 策略ID
        params: {
            'group_id': str  # 目标分组ID
        }
    
    返回：
        dict: 分配结果
    
    示例：
        POST /api/strategy/strategy_123/group
        {
            "group_id": "trend"
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        group_id = params.get('group_id')
        success = strategy_service.assign_strategy_to_group(strategy_id, group_id, owner_id=_owner_id(request))
        
        if success:
            return {
                'status': 'success',
                'message': f'策略 {strategy_id} 已分配到分组 {group_id}'
            }
        else:
            return {
                'status': 'error',
                'message': '策略分配失败，策略或分组不存在'
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"分配策略到分组失败: {e}")
        raise HTTPException(status_code=500, detail="分配策略到分组失败")


@app.get("/api/strategy/tags")
def get_all_strategy_tags(request: Request):
    """
    获取所有使用过的标签
    
    返回：
        List[str]: 标签列表
    
    示例：
        GET /api/strategy/tags
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        tags = strategy_service.get_all_tags(owner_id=_owner_id(request))
        
        return {
            'status': 'success',
            'data': tags,
            'count': len(tags)
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取策略标签失败: {e}")
        raise HTTPException(status_code=500, detail="获取策略标签失败")


@app.get("/api/strategy/tags/statistics")
def get_tag_statistics(request: Request):
    """
    获取标签使用统计
    
    返回：
        Dict[str, int]: 标签使用次数统计
    
    示例：
        GET /api/strategy/tags/statistics
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        stats = strategy_service.get_tag_statistics(owner_id=_owner_id(request))
        
        return {
            'status': 'success',
            'data': stats,
            'count': len(stats)
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取标签统计失败: {e}")
        raise HTTPException(status_code=500, detail="获取标签统计失败")


@app.get("/api/strategy/by-tags")
def get_strategies_by_tags(
    request: Request,
    tags: str = Query(description="标签，多个标签用逗号分隔"),
    match_all: bool = Query(default=False, description="是否匹配所有标签"),
    limit: int = Query(default=100, ge=1, le=100, description="每页数量上限100"),
    offset: int = Query(default=0, ge=0, description="偏移量")
):
    """
    按标签获取策略
    
    参数：
        tags: 标签列表，用逗号分隔
        match_all: True表示匹配所有标签，False表示匹配任一标签
    
    返回：
        List[Dict]: 策略列表
    
    示例：
        GET /api/strategy/by-tags?tags=经典,趋势
        GET /api/strategy/by-tags?tags=经典,趋势&match_all=true
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        tag_list = _parse_tags(tags)
        strategies = strategy_service.get_strategies_by_tags(tag_list, match_all, owner_id=_owner_id(request))
        strategies, total = _page_slice(strategies, limit, offset)
        result = []
        for strategy in strategies:
            result.append({
                'strategy_id': strategy.strategy_id,
                'plugin_type': strategy.plugin_type,
                'parameters': strategy.parameters,
                'enabled': strategy.enabled,
                'group': strategy.group,
                'tags': strategy.tags,
                'created_at': strategy.created_at.isoformat(),
                'updated_at': strategy.updated_at.isoformat()
            })
        
        return {
            'status': 'success',
            'data': result,
            'count': len(result),
            'total': total
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"按标签获取策略失败: {e}")
        raise HTTPException(status_code=500, detail="按标签获取策略失败")


@app.post("/api/strategy/{strategy_id:(?!batch$)[^/]+}/tags")
def add_strategy_tags(strategy_id: str, params: Dict[str, Any], request: Request):
    """
    为策略添加标签
    
    参数：
        strategy_id: 策略ID
        params: {
            'tags': List[str]  # 要添加的标签列表
        }
    
    返回：
        dict: 添加结果
    
    示例：
        POST /api/strategy/strategy_123/tags
        {
            "tags": ["经典", "趋势"]
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        tags = params.get('tags', [])
        if not tags:
            raise HTTPException(status_code=400, detail="tags不能为空")
        success = strategy_service.add_strategy_tags(strategy_id, tags, owner_id=_owner_id(request))
        
        if success:
            return {
                'status': 'success',
                'message': f'为策略 {strategy_id} 添加标签成功',
                'tags': tags
            }
        else:
            return {
                'status': 'error',
                'message': '添加标签失败，策略不存在'
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"添加策略标签失败: {e}")
        raise HTTPException(status_code=500, detail="添加策略标签失败")


@app.delete("/api/strategy/{strategy_id:(?!batch$)[^/]+}/tags")
def remove_strategy_tags(strategy_id: str, params: Dict[str, Any], request: Request):
    """
    从策略移除标签
    
    参数：
        strategy_id: 策略ID
        params: {
            'tags': List[str]  # 要移除的标签列表
        }
    
    返回：
        dict: 移除结果
    
    示例：
        DELETE /api/strategy/strategy_123/tags
        {
            "tags": ["过时"]
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        tags = params.get('tags', [])
        if not tags:
            raise HTTPException(status_code=400, detail="tags不能为空")
        success = strategy_service.remove_strategy_tags(strategy_id, tags, owner_id=_owner_id(request))
        
        if success:
            return {
                'status': 'success',
                'message': f'从策略 {strategy_id} 移除标签成功',
                'tags': tags
            }
        else:
            return {
                'status': 'error',
                'message': '移除标签失败，策略不存在'
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"移除策略标签失败: {e}")
        raise HTTPException(status_code=500, detail="移除策略标签失败")


def _valid_str_list(v, cap=500):
    return (isinstance(v,list) and 0<len(v)<=cap
            and all(isinstance(x,str) and x.strip() and len(x)<=200 for x in v))

def _valid_batch_count(c, req):
    return isinstance(c,int) and not isinstance(c,bool) and 0<=c<=req

@app.post("/api/strategy/batch/group")
def batch_update_strategy_group(params: Dict[str, Any], request: Request):
    """
    批量更新策略分组
    
    参数：
        params: {
            'strategy_ids': List[str],  # 策略ID列表
            'group_id': str           # 目标分组ID
        }
    
    返回：
        dict: 批量更新结果
    
    示例：
        POST /api/strategy/batch/group
        {
            "strategy_ids": ["strategy_1", "strategy_2"],
            "group_id": "trend"
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        strategy_ids = params.get('strategy_ids', [])
        group_id = params.get('group_id')
        if not _valid_str_list(strategy_ids) or not isinstance(group_id,str) or not group_id.strip():
            raise HTTPException(status_code=400, detail="strategy_ids/group_id 不能为空")
        
        updated_count = strategy_service.batch_update_strategy_group(strategy_ids, group_id, owner_id=_owner_id(request))
        if not _valid_batch_count(updated_count, len(set(strategy_ids))):
            raise HTTPException(status_code=500, detail={
                'status': 'error', 'message': '批量更新分组失败(参数超限或持久化失败)',
                'updated_count': 0})
        _req = len(set(strategy_ids))
        if updated_count == 0:
            raise HTTPException(status_code=409, detail={
                'status': 'error', 'message': '批量更新分组零成功',
                'updated_count': 0, 'requested_count': _req})
        _body = {
            'status': 'success' if updated_count >= _req else 'partial',
            'degraded': updated_count < _req,
            'message': f'已更新 {updated_count}/{_req} 个策略的分组',
            'updated_count': updated_count, 'requested_count': _req,
            'not_updated_count': max(0, _req - updated_count)
        }
        return JSONResponse(status_code=200 if updated_count >= _req else 207, content=_body)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"批量更新策略分组失败: {e}")
        raise HTTPException(status_code=500, detail="批量更新策略分组失败")


@app.post("/api/strategy/batch/tags")
def batch_add_strategy_tags(params: Dict[str, Any], request: Request):
    """
    批量为策略添加标签
    
    参数：
        params: {
            'strategy_ids': List[str],  # 策略ID列表
            'tags': List[str]           # 要添加的标签列表
        }
    
    返回：
        dict: 批量添加结果
    
    示例：
        POST /api/strategy/batch/tags
        {
            "strategy_ids": ["strategy_1", "strategy_2"],
            "tags": ["经典", "趋势"]
        }
    """
    try:
        strategy_service = get_strategy_service()
        if not strategy_service:
            raise HTTPException(status_code=503, detail="策略服务不可用")
        
        strategy_ids = params.get('strategy_ids', [])
        tags = params.get('tags', [])
        if not _valid_str_list(strategy_ids) or not _valid_str_list(tags, cap=50):
            raise HTTPException(status_code=400, detail="strategy_ids/tags 不能为空")
        
        updated_count = strategy_service.batch_add_strategy_tags(strategy_ids, tags, owner_id=_owner_id(request))
        if not _valid_batch_count(updated_count, len(set(strategy_ids))):
            raise HTTPException(status_code=500, detail={
                'status': 'error', 'message': '批量添加标签失败(参数超限或持久化失败)',
                'updated_count': 0, 'tags': tags})
        _req = len(set(strategy_ids))
        if updated_count == 0:
            raise HTTPException(status_code=409, detail={
                'status': 'error', 'message': '批量添加标签零成功',
                'updated_count': 0, 'requested_count': _req, 'tags': tags})
        _body = {
            'status': 'success' if updated_count >= _req else 'partial',
            'degraded': updated_count < _req,
            'message': f'已为 {updated_count}/{_req} 个策略添加标签',
            'updated_count': updated_count, 'requested_count': _req,
            'not_updated_count': max(0, _req - updated_count),
            'tags': tags
        }
        return JSONResponse(status_code=200 if updated_count >= _req else 207, content=_body)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"批量添加策略标签失败: {e}")
        raise HTTPException(status_code=500, detail="批量添加策略标签失败")


# ===========================================
# 板块资金流数据API
# ===========================================


@app.get("/api/sector/fund-flow/ranking")
def get_sector_fund_flow_ranking(
    date_range: str = Query(default="today", description="日期范围：today, 3d, 7d, 30d等"),
    sort_by: str = Query(default="main_net_inflow", description="排序字段：main_net_inflow, super_large_inflow等")
):
    """
    获取板块资金流排行榜

    参数：
        date_range: 日期范围，支持 today, 3d, 7d, 30d 等格式
        sort_by: 排序字段，如 main_net_inflow, super_large_inflow 等

    返回：
        List[Dict]: 板块资金流排行榜数据

    示例：
        GET /api/sector/fund-flow/ranking?date_range=today&sort_by=main_net_inflow
    """
    if date_range not in ('today', '3d', '5d', '7d', '10d', '30d'):
        raise HTTPException(status_code=400, detail="date_range非法")
    if sort_by not in ('main_net_inflow', 'retail_net_inflow', 'large_inflow',
                       'medium_inflow', 'small_inflow', 'change_pct',
                       'avg_change_pct', 'total_turnover'):
        raise HTTPException(status_code=400, detail="sort_by非法")
    try:
        sector_service = data_manager.get_sector_fund_flow_service()
        if sector_service is None:
            raise HTTPException(status_code=503, detail="板块数据服务不可用")
        df = sector_service.get_sector_fund_flow_ranking(date_range=date_range, sort_by=sort_by)
        if df is None:
            raise HTTPException(status_code=503, detail='板块数据查询失败,不冒充暂无数据')
        if df is not None and df.attrs.get('error'):
            raise HTTPException(status_code=503, detail='板块数据查询失败,不冒充暂无数据')

        if df is not None and not df.empty:
            _idcs = [c for c in ('sector_id','sector_code','code') if c in df.columns]
            if not _idcs:
                _idcs = [c for c in ('sector_name','name') if c in df.columns]
            if not _idcs:
                raise HTTPException(status_code=503, detail='板块排行身份不可证')
            _idc = _idcs[0]
            _ids = [str(v).strip() for v in df[_idc]]
            if any(not v or v.lower() in ('nan','none','nat') for v in _ids) or len(set(_ids)) != len(_ids):
                raise HTTPException(status_code=503, detail='板块排行身份空/重复')
            for _oc in _idcs[1:]:
                _ovals = [str(v).strip() for v in df[_oc]]
                if any(not v or v.lower() in ('nan','none','nat') for v in _ovals) or len(set(_ovals)) != len(_ovals):
                    raise HTTPException(status_code=503, detail='板块排行身份空/重复')
                _fwd = dict(zip(_ids, _ovals)); _rev = dict(zip(_ovals, _ids))
                if len(_fwd) != len(_ids) or len(_rev) != len(_ovals):
                    raise HTTPException(status_code=503, detail='板块排行多身份列冲突')
            for _nc in df.columns:
                if _nc in ('main_net_inflow','super_large_inflow','large_inflow','medium_inflow','small_inflow','change_pct','turnover_rate','avg_change_pct','total_turnover','super_large_net_inflow','large_net_inflow','medium_net_inflow','small_net_inflow','main_net_inflow_ratio','change_percent','amount','volume'):
                    if df[_nc].dtype == bool or any(isinstance(v, bool) for v in df[_nc]):
                        raise HTTPException(status_code=503, detail='板块排行数值bool非法')
                    _vals = pd.to_numeric(df[_nc], errors='coerce')
                    if _vals.isna().any() or not np.isfinite(_vals.astype(float)).all():
                        raise HTTPException(status_code=503, detail='板块排行数值非有限')
            if sort_by not in df.columns:
                raise HTTPException(status_code=503, detail='板块排行排序字段缺失不可证')
            _sv=pd.to_numeric(df[sort_by],errors='coerce')
            if _sv.isna().any() or not np.isfinite(_sv.astype(float)).all():
                raise HTTPException(status_code=503, detail='板块排行排序字段非有限')
            if len(_sv)>1 and bool((_sv.diff().iloc[1:]>1e-9).any()):
                raise HTTPException(status_code=503, detail='板块排行未按排序字段降序')
            _asof = df.attrs.get('as_of')
            _stale = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('stale'))
            _as_of_age_days = None
            _as_of_business_age_days = None
            if not _asof:
                _stale = True  # 无as_of不可证新鲜,按stale/degraded披露
            if _asof:
                try:
                    _ao = _as_utc(_asof)
                    if pd.isna(_ao) or _ao > pd.Timestamp.now(tz='UTC') + pd.Timedelta(seconds=300):
                        raise HTTPException(status_code=503, detail='板块排行 as_of 非法/未来')
                    # as_of 是数据截止日,新鲜度与聚合窗口无关:容忍上一交易日
                    # (周末口径:周五数据周一仍 fresh),超过 1 个工作日即 stale。
                    # 此前 today 窗口+7 天,7 天前数据仍报 fresh。
                    _today_d = pd.Timestamp.now().normalize()
                    _ao_d = _local_date(_ao).tz_localize(None)
                    _as_of_age_days = int((_today_d - _ao_d).days)
                    _as_of_business_age_days = int(np.busday_count(
                        _ao_d.date(), _today_d.date())) if _as_of_age_days > 0 else 0
                    if _as_of_business_age_days > 1:
                        _stale = True
                except HTTPException:
                    raise
                except Exception:
                    raise HTTPException(status_code=503, detail='板块排行 as_of 不可解析')
            _trunc = len(df) > 500
            result = df.head(500).to_dict(orient="records")
            return {
                "status": "partial" if _trunc else "success",
                "data": result,
                "count": len(result),
                "total": len(df), "truncated": _trunc, "partial": _trunc,
                "degraded": _trunc or _stale or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('degraded')) or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('partial')), "stale": _stale, "as_of": _asof, "as_of_age_days": _as_of_age_days, "as_of_business_age_days": _as_of_business_age_days, "params": {"date_range": date_range, "sort_by": sort_by}
            }
        else:
            return {
                "status": "empty",
                "data": [],
                "count": 0,
                "data_available": False, "degraded": True, "stale": __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('stale')) if df is not None else False,
                "message": "暂无数据"
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取板块资金流排行榜失败: {e}")
        raise HTTPException(status_code=500, detail="获取板块资金流排行榜失败")



def _validate_sector_rows(df, *, period=None, date=None):
    """趋势/分时坏行门:全部日期列逐列查且互核,数值列有限且元素级非bool。"""
    _dcs = [c for c in ('date','datetime','time','timestamp','trade_date','as_of') if c in df.columns]
    if not _dcs:
        raise HTTPException(status_code=503, detail='板块数据缺日期列')
    _parsed = {}
    for _dc in _dcs:
        if any(isinstance(_v, bool) for _v in df[_dc]):
            raise HTTPException(status_code=503, detail='板块日期bool非法')
        _t = _series_as_utc(df[_dc])
        if _t.isna().any() or (_t > pd.Timestamp.now(tz='UTC') + pd.Timedelta(days=1)).any():
            raise HTTPException(status_code=503, detail='板块数据日期非法/未来')
        _parsed[_dc] = _t
    _times = _parsed[_dcs[0]]
    _local_tz = datetime.now().astimezone().tzinfo
    for _dc in _dcs[1:]:
        _a, _b = _times, _parsed[_dc]
        # 同精度(两列都有非零时刻)须逐行相等;一列纯日期才按日互核
        _a_timed = bool(((_a.dt.tz_convert(_local_tz).dt.hour != 0) |
                         (_a.dt.tz_convert(_local_tz).dt.minute != 0) |
                         (_a.dt.tz_convert(_local_tz).dt.second != 0)).any())
        _b_timed = bool(((_b.dt.tz_convert(_local_tz).dt.hour != 0) |
                         (_b.dt.tz_convert(_local_tz).dt.minute != 0) |
                         (_b.dt.tz_convert(_local_tz).dt.second != 0)).any())
        if _a_timed and _b_timed:
            if not (_a == _b).all():
                raise HTTPException(status_code=503, detail='板块多日期列冲突')
        elif not ((_a.dt.tz_convert(_local_tz).dt.normalize() ==
                   _b.dt.tz_convert(_local_tz).dt.normalize())).all():
            raise HTTPException(status_code=503, detail='板块多日期列冲突')
    if _times.duplicated().any():
        raise HTTPException(status_code=503, detail='板块数据日期重复')
    if len(_times) > 1 and not _times.is_monotonic_increasing:
        # tail(500) 取最新前提是升序;乱序/降序会把旧数据当最新交付
        raise HTTPException(status_code=503, detail='板块数据日期非单调升序')
    if period is not None and (_times < pd.Timestamp.now(tz='UTC').normalize() - pd.Timedelta(days=int(period)+7)).any():
        raise HTTPException(status_code=503, detail='板块趋势日期超出请求窗口')
    if date is not None and (_times.dt.tz_convert(_local_tz).dt.normalize().dt.tz_localize(None) != pd.Timestamp(date).normalize()).any():
        raise HTTPException(status_code=503, detail='板块分时日期与请求不一致')
    for _nc in df.columns:
        if _nc in ('main_net_inflow','super_large_inflow','large_inflow','medium_inflow','small_inflow','change_pct','turnover_rate','net_inflow','inflow','outflow','super_large_net_inflow','large_net_inflow','medium_net_inflow','small_net_inflow','main_net_inflow_ratio','change_percent','amount','volume'):
            # 元素级bool检查:object列混入True/False时dtype!=bool,to_numeric会变1/0
            if df[_nc].dtype == bool or any(isinstance(_v, bool) or type(_v).__name__ in ('bool_', 'bool') for _v in df[_nc]):
                raise HTTPException(status_code=503, detail='板块数值bool非法')
            _vals = pd.to_numeric(df[_nc], errors='coerce')
            if _vals.isna().any() or not np.isfinite(_vals.astype(float)).all():
                raise HTTPException(status_code=503, detail='板块数值非有限')

@app.get("/api/sector/fund-flow/trend/{sector_id}")
def get_sector_historical_trend(
    sector_id: str,
    period: int = Query(default=30, ge=1, le=3650, description="历史天数，默认30天")
):
    """
    获取单板块历史趋势数据

    参数：
        sector_id: 板块ID，如 BK0001
        period: 历史天数，默认30天

    返回：
        List[Dict]: 板块历史趋势数据

    示例：
        GET /api/sector/fund-flow/trend/BK0001?period=30
    """
    try:
        # 通过UnifiedDataManager获取板块数据服务
        sector_service = data_manager.get_sector_fund_flow_service()
        if sector_service is None:
            raise HTTPException(status_code=503, detail="板块数据服务不可用")

        # 获取历史趋势数据
        df = sector_service.get_sector_historical_trend(sector_id=sector_id, period=period)
        if df is None:
            raise HTTPException(status_code=503, detail='板块数据查询失败,不冒充暂无数据')
        if df is not None and df.attrs.get('error'):
            raise HTTPException(status_code=503, detail='板块数据查询失败,不冒充暂无数据')

        if df is not None and not df.empty:
            _seen_id=False
            for _idc in ('sector_id','sector_code','code'):
                if _idc in df.columns:
                    _seen_id=True
                    if any(str(v).strip() != str(sector_id) for v in df[_idc]):
                        raise HTTPException(status_code=503, detail='板块数据身份不一致/含无身份行')
            if not _seen_id:
                raise HTTPException(status_code=503, detail='板块数据身份不可证')
            _validate_sector_rows(df, period=period)
            _dc_t=next(c for c in ('date','datetime','time','timestamp','trade_date','as_of') if c in df.columns)
            _latest=_series_as_utc(df[_dc_t]).max()
            _trend_stale=(pd.Timestamp.now().normalize()-_local_date(_latest).tz_localize(None)).days>7
            result = df.tail(500).to_dict(orient="records")
            _part = len(df) > 500 or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('partial'))
            return {
                "status": "partial" if _part else "success",
                "data": result,
                "count": len(result),
                "total": len(df), "truncated": len(df) > 500, "partial": _part,
                "degraded": _trend_stale or len(df) > 500 or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('degraded')) or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('partial')), "stale": _trend_stale or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('stale')), "as_of": df.attrs.get('as_of') or str(_latest.date()), "params": {"sector_id": sector_id, "period": period}
            }
        else:
            return {
                "status": "empty",
                "data": [],
                "count": 0,
                "data_available": False, "degraded": True, "stale": __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('stale')) if df is not None else False,
                "message": f"板块 {sector_id} 暂无 {period} 天历史数据"
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取板块历史趋势失败: {e}")
        raise HTTPException(status_code=500, detail="获取板块历史趋势失败")


@app.get("/api/sector/fund-flow/intraday/{sector_id}")
def get_sector_intraday_flow(
    sector_id: str,
    date: str = Query(default=None, description="查询日期，格式YYYY-MM-DD，默认今日")
):
    """
    获取板块分时资金流数据

    参数：
        sector_id: 板块ID，如 BK0001
        date: 查询日期，格式 YYYY-MM-DD，默认今日

    返回：
        List[Dict]: 板块分时资金流数据

    示例：
        GET /api/sector/fund-flow/intraday/BK0001?date=2024-01-01
    """
    try:
        # 如果没有指定日期，使用今日
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        # 验证日期格式
        try:
            _d=datetime.strptime(date, "%Y-%m-%d")
            if _d.date() > datetime.now().date():
                raise HTTPException(status_code=400, detail="未来日期拒绝")
        except HTTPException:
            raise
        except ValueError:
            raise HTTPException(status_code=400, detail="日期格式错误，请使用 YYYY-MM-DD 格式")

        # 通过UnifiedDataManager获取板块数据服务
        sector_service = data_manager.get_sector_fund_flow_service()
        if sector_service is None:
            raise HTTPException(status_code=503, detail="板块数据服务不可用")

        # 获取分时资金流数据
        df = sector_service.get_sector_intraday_flow(sector_id=sector_id, date=date)
        if df is None:
            raise HTTPException(status_code=503, detail='板块数据查询失败,不冒充暂无数据')
        if df is not None and df.attrs.get('error'):
            raise HTTPException(status_code=503, detail='板块数据查询失败,不冒充暂无数据')

        if df is not None and not df.empty:
            _seen_id=False
            for _idc in ('sector_id','sector_code','code'):
                if _idc in df.columns:
                    _seen_id=True
                    if any(str(v).strip() != str(sector_id) for v in df[_idc]):
                        raise HTTPException(status_code=503, detail='板块数据身份不一致/含无身份行')
            if not _seen_id:
                raise HTTPException(status_code=503, detail='板块数据身份不可证')
            _validate_sector_rows(df, date=date)
            result = df.tail(500).to_dict(orient="records")
            _part = len(df) > 500 or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('partial'))
            return {
                "status": "partial" if _part else "success",
                "data": result,
                "count": len(result),
                "total": len(df), "truncated": len(df) > 500, "partial": _part,
                "degraded": len(df) > 500 or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('degraded')) or __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('partial')), "stale": __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('stale')), "as_of": df.attrs.get('as_of'), "params": {"sector_id": sector_id, "date": date}
            }
        else:
            return {
                "status": "empty",
                "data": [],
                "count": 0,
                "data_available": False, "degraded": True, "stale": __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(df.attrs.get('stale')) if df is not None else False,
                "message": f"板块 {sector_id} 在 {date} 暂无分时数据"
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取板块分时资金流失败: {e}")
        raise HTTPException(status_code=500, detail="获取板块分时资金流失败")


@app.post("/api/sector/fund-flow/import")
def import_sector_historical_data(params: Dict[str, Any]):
    """
    导入板块历史数据

    参数：
        params: {
            'source': str,      # 数据源名称，如 'akshare', 'eastmoney'
            'start_date': str,  # 开始日期 YYYY-MM-DD
            'end_date': str,    # 结束日期 YYYY-MM-DD
        }

    返回：
        dict: 导入结果，包含成功状态和处理数量

    示例：
        POST /api/sector/fund-flow/import
        {
            "source": "akshare",
            "start_date": "2024-01-01",
            "end_date": "2024-01-31"
        }
    """
    try:
        # 验证必要参数
        source = params.get('source')
        start_date = params.get('start_date')
        end_date = params.get('end_date')

        if not all([source, start_date, end_date]):
            raise HTTPException(status_code=400, detail="缺少必要参数：source, start_date, end_date")

        # 验证日期格式
        try:
            _sd = datetime.strptime(start_date, "%Y-%m-%d")
            _ed = datetime.strptime(end_date, "%Y-%m-%d")
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="日期格式错误，请使用 YYYY-MM-DD 格式")
        if _sd > _ed or _ed > datetime.now() or (_ed-_sd).days>366:
            raise HTTPException(status_code=400, detail="日期范围非法: 起止倒置/未来/跨度超366天")
        if source not in ('akshare','eastmoney','tushare','baostock'):
            raise HTTPException(status_code=400, detail="source不在白名单")

        # 通过UnifiedDataManager获取板块数据服务
        sector_service = data_manager.get_sector_fund_flow_service()
        if sector_service is None:
            raise HTTPException(status_code=503, detail="板块数据服务不可用")

        # 执行历史数据导入
        import_result = sector_service.import_sector_historical_data(
            source=source,
            start_date=start_date,
            end_date=end_date
        )

        _sb = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool
        _echo = {"source": source, "start_date": start_date, "end_date": end_date}
        if not isinstance(import_result, dict):
            return {"status": "error", "degraded": True, "partial": False,
                    "error": "导入回执非对象", "message": "导入失败:回执非对象",
                    "processed_count": 0, "failed_count": None, "params": _echo}
        _fc = import_result.get('failed_count', 0)
        _fc_ok = isinstance(_fc, int) and not isinstance(_fc, bool) and _fc >= 0
        _pc = import_result.get('processed_count')
        _pc_ok = isinstance(_pc, int) and not isinstance(_pc, bool) and _pc >= 0
        _ist = str(import_result.get('status') or '').strip().lower()
        # error/degraded/partial 标记不得被 success=True 洗白
        _err = import_result.get('error')
        _has_err = _err is not None and str(_err).strip() not in ('', 'None', 'null')
        _errs = import_result.get('errors')
        if _errs:
            _has_err = True
            _err = _err or str(_errs)
        _degraded = _sb(import_result.get('degraded')) or _sb(
            import_result.get('is_degraded'))
        _partial_mark = _sb(import_result.get('partial')) or _ist in (
            'partial', 'degraded', 'no_data')
        # source/date_range 身份互核:缺失=不可证降partial,不一致=partial透传
        _reasons = []
        _rsrc = import_result.get('source')
        if _rsrc is None or str(_rsrc).strip() == '':
            _reasons.append('source_unverified')
        elif str(_rsrc).strip().lower() != str(source).strip().lower():
            _reasons.append(f'source_mismatch:{_rsrc}!={source}')
        _dr = import_result.get('date_range')
        _rstart = import_result.get('start_date')
        _rend = import_result.get('end_date')
        if isinstance(_dr, dict):
            _rstart = _rstart or _dr.get('start_date') or _dr.get('start')
            _rend = _rend or _dr.get('end_date') or _dr.get('end')
        elif isinstance(_dr, str) and ' to ' in _dr:
            _rstart, _rend = [x.strip() for x in _dr.split(' to ', 1)]
        if not _rstart or not _rend:
            _reasons.append('date_range_unverified')
        elif str(_rstart)[:10] != start_date or str(_rend)[:10] != end_date:
            _reasons.append(f'date_range_mismatch:{_rstart}..{_rend}')
        _actual = import_result.get('actual_date')
        if _actual and not (start_date <= str(_actual)[:10] <= end_date):
            _reasons.append(f'actual_date_out_of_range:{_actual}')
        _success = _sb(import_result.get('success', False))
        if not _success or _ist in ('failed', 'error', 'cancelled') \
                or not _fc_ok or not _pc_ok:
            return {
                "status": "error", "degraded": True, "partial": False,
                "error": str(_err) if _has_err else '导入失败',
                "message": str(_err) if _has_err else '导入失败',
                "processed_count": _pc if _pc_ok else 0,
                "failed_count": _fc if _fc_ok else None,
                "params": _echo}
        _partial = bool(_partial_mark or _degraded or _has_err or _reasons
                        or _ist not in ('', 'completed', 'success', 'ok')
                        or _fc > 0 or _pc == 0)
        _msg = import_result.get('message')
        if _partial:
            _detail = ';'.join(_reasons) or (
                str(_err) if _has_err else _ist or 'partial')
            _msg = f'导入部分完成/降级: {_detail}'
        return {
            "status": "partial" if _partial else "success",
            "degraded": bool(_degraded or _partial),
            "partial": _partial,
            "error": str(_err) if _has_err else None,
            "identity_reasons": _reasons,
            "failed_count": _fc,
            "message": _msg or '导入成功',
            "processed_count": _pc,
            "params": _echo
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"导入板块历史数据失败: {e}")
        raise HTTPException(status_code=500, detail="导入板块历史数据失败")


@app.get("/api/sector/fund-flow/status")
def get_sector_service_status():
    """
    获取板块资金流服务状态

    返回：
        dict: 服务状态信息，包括可用性、数据源等

    示例：
        GET /api/sector/fund-flow/status
    """
    try:
        # 通过UnifiedDataManager获取板块数据服务
        sector_service = data_manager.get_sector_fund_flow_service()

        if sector_service is None:
            return {
                "status": "unavailable",
                "message": "板块数据服务不可用",
                "data_sources": []
            }

        _st = {}
        try:
            _st = sector_service.get_service_status() or {}
        except Exception:
            _st = {}
        # 真实字段 initialized/tet_pipeline_available;available_sources_count不存在不编造0
        _init = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(_st.get('initialized', _st.get('is_initialized')))  # 字符串false不冒充已初始化
        _tet = _st.get('tet_pipeline_available')
        from core.bool_parsing import strict_bool as _sb2
        _tet_ok = _sb2(_tet) if _tet is not None else None
        _avail = _init and _tet_ok is True
        status_info = {
            "status": "available" if _avail else "degraded",
            "message": "板块数据服务运行正常" if _avail else "板块数据服务未初始化或管道不可用",
            "service_type": "SectorDataService",
            "is_initialized": _init,
            "tet_pipeline_available": _tet_ok,
            "cache_manager_available": (_sb2(_st.get('cache_manager_available'))
                                        if _st.get('cache_manager_available') is not None else None),
            "table_manager_available": (_sb2(_st.get('table_manager_available'))
                                        if _st.get('table_manager_available') is not None else None),
            "available_sources_count": (_st.get('available_sources_count')
                                        if isinstance(_st.get('available_sources_count'), int)
                                        and not isinstance(_st.get('available_sources_count'), bool)
                                        and _st.get('available_sources_count') >= 0 else None),
            "timestamp": datetime.now().isoformat()
        }

        # 如果有其他状态信息，可以在这里添加
        # 例如：可用数据源、缓存状态等

        return status_info

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取板块服务状态失败: {e}")
        return {
            "status": "error",
            "message": "获取服务状态失败",
            "data_sources": []
        }

# ===========================================
# 混合推荐API
# ===========================================

def _hybrid_bad_reason(result, stock_codes=None):
    """推荐身份/重复/分数/未来时间校验;坏推荐整批拒绝不500不交付。"""
    import math as _m
    if not isinstance(result, dict):
        return 'result_not_dict'
    _recs=result.get('recommendations')
    if _recs is None:
        return None
    if not isinstance(_recs,(list,tuple)):
        return 'recommendations_not_list'
    _seen=set()
    for _r in _recs:
        if not isinstance(_r,dict):
            return 'recommendation_not_dict'
        _vals=[_r.get(k) for k in ('stock_code','code','symbol','ts_code') if _r.get(k) is not None]
        if not _vals or any(not isinstance(v,str) or not v.strip() for v in _vals):
            return 'recommendation_identity_missing'
        from core.symbol_identity import identity_conflict as _icf, symbols_match as _sm
        if _icf(_vals):
            return 'recommendation_identity_conflict'
        _key=str(_vals[0]).strip().upper()
        # 规范键:裸码+市场
        from core.symbol_identity import a_share_market_code as _amc
        _mkt,_bare=_amc(_vals[0]); _key=f"{_bare}.{_mkt}" if _mkt else _key
        if _key in _seen:
            return 'recommendation_duplicate'
        _seen.add(_key)
        if stock_codes and not any(_sm(_vals[0],c) for c in stock_codes):
            return 'recommendation_not_requested'
        for _sk in ('score','agreement_score','confidence'):
            if _sk in _r and _r[_sk] is not None:
                _v=_r[_sk]
                if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(float(_v)) or not (0<=float(_v)<=1):
                    return f'recommendation_bad_{_sk}'
        for _tk in ('timestamp','created_at','generated_at','as_of','date'):
            if _r.get(_tk) is not None:
                try:
                    _t=_as_utc(_r[_tk])
                    if pd.isna(_t) or _t>pd.Timestamp.now(tz='UTC')+pd.Timedelta(days=1):
                        return 'recommendation_future_time'
                except Exception:
                    return 'recommendation_bad_time'
    return None

def _hybrid_status(result):
    """内层degraded/errors/空推荐不得被外层ok遮盖。"""
    _sb = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool
    if not isinstance(result,dict):
        return 'error'
    if _hybrid_bad_reason(result):
        return 'error'
    _recs = result.get('recommendations')
    _st = str(result.get('status') or ('ok' if _recs else 'empty')).strip().lower()
    if _st not in ('ok', 'success', 'partial', 'degraded', 'empty', 'error'):
        _st = 'degraded'
    if _st in ('ok', 'success'):
        if (('success' in result and not _sb(result.get('success'), default=False))
                or ('ok' in result and not _sb(result.get('ok'), default=False))
                or _sb(result.get('degraded')) or _sb(result.get('partial'))
                or result.get('error') or result.get('errors')):
            _st = 'degraded'
        elif not _recs:
            _st = 'empty'
    return _st


@app.post("/api/hybrid/recommendation")
async def get_hybrid_recommendation(params: Dict[str, Any], request: Request):
    """
    获取混合推荐结果
    
    参数：
        params: {
            'user_id': str,           # 用户ID
            'context': Dict,          # 推荐上下文
            'stock_codes': List[str]  # 股票代码列表（可选）
        }
        
    返回：
        dict: 包含混合推荐结果和元数据
    """
    # 获取混合推荐引擎
    engine = await get_hybrid_engine()
    if not engine:
        raise HTTPException(status_code=503, detail="混合推荐引擎不可用")
        
    # 提取参数: user_id 只能是租户内子标识, 服务端派生全局 user_id,
    # 客户端无法冒充其他租户的用户(画像/历史串号)。
    client_user_id = params.get('user_id')
    context = params.get('context', {})
    stock_codes = params.get('stock_codes', [])
    if not isinstance(client_user_id, str) or not client_user_id.strip():
        raise HTTPException(status_code=400, detail="缺少必要参数: user_id")
    client_user_id = client_user_id.strip()
    if len(client_user_id) > 128:
        raise HTTPException(status_code=400, detail="user_id 过长")
    # 批次4: stock_codes 上限 (此前无上限, 单请求可塞全市场放大计算)
    if stock_codes is None:
        stock_codes = []
    if (not isinstance(stock_codes, (list, tuple)) or len(stock_codes) > 500
            or any(not isinstance(c, str) or not c.strip() or len(c) > 32
                   for c in stock_codes)):
        raise HTTPException(status_code=400,
                            detail="stock_codes 须为 <=500 个代码字符串")
    stock_codes = list(stock_codes)
    # context大小/深度上限(迭代102: 巨型context进缓存键哈希与融合)
    if context is None:
        context = {}
    if not isinstance(context, dict):
        raise HTTPException(status_code=400, detail="context 须为对象")
    try:
        import json as _json_ctx
        if len(_json_ctx.dumps(context, default=str)) > 65536:
            raise HTTPException(status_code=413, detail="context 过大")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="context 不可序列化")
    def _depth(_o, _d=0):
        if _d > 8:
            return _d
        if isinstance(_o, dict):
            return max([_depth(v, _d + 1) for v in _o.values()] or [_d])
        if isinstance(_o, (list, tuple)):
            return max([_depth(v, _d + 1) for v in _o] or [_d])
        return _d
    if _depth(context) > 8:
        raise HTTPException(status_code=400, detail="context 嵌套过深")
    tenant = getattr(request.state, "tenant", None)
    tenant_id = getattr(tenant, "tenant_id", None) or "__unauthenticated__"
    # 批次4 冒号碰撞: tenant_id 含 ':' 时 f"{tenant}:{user}" 可与另一
    # 租户拼接碰撞; 长度前缀编码消除歧义
    user_id = f"{len(tenant_id)}:{tenant_id}:{client_user_id}"
    # iter178: 嵌套context他人user_id/owner_id原样进引擎缓存键,递归清洗
    def _scrub(_o):
        if isinstance(_o,dict):
            return {k:(user_id if k=='user_id' else _scrub(v)) for k,v in _o.items() if k not in ('owner_id','tenant_id')}
        if isinstance(_o,list):
            return [_scrub(x) for x in _o]
        return _o
    context = _scrub(context)
    context = {**context, 'user_id': user_id}

    # 请求推荐
    _mark_compute_started(request)
    request_id = await engine.request_hybrid_recommendation(user_id, context, stock_codes, owner_id=_owner_id(request))
    
    # 获取结果
    result = await engine.get_recommendation_by_request_id(request_id, timeout=30, owner_id=_owner_id(request))
    
    if result:
        _bad=_hybrid_bad_reason(result, stock_codes or None)
        if _bad:
            raise HTTPException(status_code=503, detail={'status':'error','request_id':request_id,'errors':[_bad]})
        _st = _hybrid_status(result)
        if _st in ('partial','degraded','empty'):
            result = {**result, 'degraded': True}
        if _st == 'error':
            raise HTTPException(status_code=503, detail={
                'status': 'error', 'request_id': request_id,
                'errors': result.get('errors', []),
                'source_status': result.get('source_status', {})})
        return {
            'status': _st,
            'request_id': request_id,
            'data': result,
            'timestamp': datetime.now().isoformat()
        }
    else:
        raise HTTPException(status_code=504, detail="获取推荐结果超时")

@app.get("/api/hybrid/recommendation/{request_id}")
async def get_hybrid_recommendation_by_id(request_id: str, request: Request):
    """
    通过请求ID获取混合推荐结果
    
    参数：
        request_id: 推荐请求ID
        
    返回：
        dict: 包含混合推荐结果和元数据
    """
    # 获取混合推荐引擎
    engine = await get_hybrid_engine()
    if not engine:
        raise HTTPException(status_code=503, detail="混合推荐引擎不可用")
        
    # 获取结果
    result = await engine.get_recommendation_by_request_id(request_id, timeout=10, owner_id=_owner_id(request))
    
    if result:
        _st = _hybrid_status(result)
        if _st in ('partial','degraded','empty'):
            result = {**result, 'degraded': True}
        if _st == 'error':
            raise HTTPException(status_code=503, detail={
                'status': 'error', 'request_id': request_id,
                'errors': result.get('errors', []),
                'source_status': result.get('source_status', {})})
        return {
            'status': _st,
            'request_id': request_id,
            'data': result,
            'timestamp': datetime.now().isoformat()
        }
    else:
        raise HTTPException(status_code=404, detail="推荐结果不存在或已过期")

@app.get("/api/hybrid/status")
async def get_hybrid_engine_status():
    """
    获取混合推荐引擎状态
    
    返回：
        dict: 混合推荐引擎状态信息
    """
    # 获取混合推荐引擎
    engine = await get_hybrid_engine()
    if not engine:
        return {
            "status": "unavailable",
            "message": "混合推荐引擎不可用",
            "timestamp": datetime.now().isoformat()
        }
        
    # 返回引擎状态
    return {
        "status": "available" if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(engine,'is_initialized',False)) else "initializing",
        "message": "混合推荐引擎运行正常" if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(getattr(engine,'is_initialized',False)) else "混合推荐引擎初始化中",
        "engine_version": getattr(engine, "version", "unknown"),
        "timestamp": datetime.now().isoformat()
    }

@app.get("/api/hybrid/cache/stats")
async def get_hybrid_cache_stats(request: Request):
    """
    获取混合推荐引擎缓存统计信息
    
    返回：
        dict: 缓存统计信息
    """
    if _owner_id(request) is not None:
        raise HTTPException(status_code=403, detail="缓存统计仅管理员")
    engine = await get_hybrid_engine()
    if not engine:
        raise HTTPException(status_code=503, detail="混合推荐引擎不可用")
    # 获取缓存统计信息
    cache_stats = await engine.get_cache_statistics()
    
    if cache_stats and not cache_stats.get('error'):
        return {
            'status': 'success',
            'data': cache_stats,
            'timestamp': datetime.now().isoformat()
        }
    return {
        'status': 'degraded',
        'data': {},
        'message': '缓存统计信息不可用',
        'timestamp': datetime.now().isoformat()
    }

@app.post("/api/hybrid/cache/warm")
async def warm_hybrid_cache(params: Dict[str, Any], request: Request):
    """
    预热混合推荐引擎缓存
    
    参数：
        params: {
            'user_ids': List[str],   # 预热用户ID列表（可选）
            'stock_codes': List[str]  # 预热股票代码列表（可选）
        }
        
    返回：
        dict: 预热结果
    """
    user_ids = params.get('user_ids', None)
    stock_codes = params.get('stock_codes', None)
    for _name, _v in (('user_ids', user_ids), ('stock_codes', stock_codes)):
        if _v is not None and (not isinstance(_v, (list, tuple)) or len(_v) > 500
                               or any(not isinstance(x, str) or not x.strip() or len(x) > 128 for x in _v)):
            raise HTTPException(status_code=400, detail=f"{_name} 须为 <=500 个字符串")
    tenant = getattr(request.state, "tenant", None)
    tenant_id = getattr(tenant, "tenant_id", None) or "__unauthenticated__"
    _is_admin = getattr(tenant, "is_admin", False) is True
    if not _is_admin and not user_ids:
        raise HTTPException(status_code=403, detail="非管理员预热须显式传本租户 user_ids,禁止默认全库热门预热")
    if user_ids is not None and _owner_id(request) is not None:
        user_ids = [f"{len(tenant_id)}:{tenant_id}:{u.strip()}" for u in user_ids]
    engine = await get_hybrid_engine()
    if not engine:
        raise HTTPException(status_code=503, detail="混合推荐引擎不可用")
    try:
        _res = await engine.warm_cache(user_ids, stock_codes)
        if not isinstance(_res, dict):
            raise HTTPException(status_code=503, detail="缓存预热无实测计数,未评估")
        from core.bool_parsing import strict_bool as _sbw
        if _res is False or (isinstance(_res, dict) and 'success' in _res and not _sbw(_res.get('success'))
                             and not _sbw(_res.get('partial'))):
            raise HTTPException(status_code=500, detail="缓存预热失败")
        _d = _res if isinstance(_res, dict) else {}
        def _cnt(_k):
            _v=_d.get(_k,0)
            if isinstance(_v,bool) or not isinstance(_v,int) or _v<0:
                raise HTTPException(status_code=503, detail="缓存预热计数非法未评估")
            return _v
        _wu, _fu, _ws = _cnt('warmed_users'), _cnt('failed_users'), _cnt('warmed_stocks')
        if _fu and not _wu:
            raise HTTPException(status_code=500, detail="缓存预热全部失败")
        if (user_ids or stock_codes) and not _wu and not _ws:
            raise HTTPException(status_code=500, detail="缓存预热零实测: 请求非空但未预热任何对象")
        _tu, _ts = _cnt('truncated_users'), _cnt('truncated_stocks')
        _ru = _d.get('requested_users')
        if _ru is not None and (isinstance(_ru, bool) or not isinstance(_ru, int) or _ru < 0):
            raise HTTPException(status_code=503, detail="缓存预热计数非法未评估")
        if _ru is not None and _wu+_fu>_ru:
            raise HTTPException(status_code=503, detail="缓存预热计数矛盾未评估")  # iter178
        if user_ids and _wu+_fu>len(user_ids):
            raise HTTPException(status_code=503, detail="缓存预热计数超请求未评估")
        _partial = bool(_fu or _tu or _ts or _sbw(_d.get('partial')))
        _body = {
            'status': 'partial' if _partial else 'success',
            'degraded': _partial,
            'message': '缓存预热部分完成/截断' if _partial else '缓存预热成功',
            'warmed_users': _wu, 'failed_users': _fu,
            'warmed_stocks': _ws,
            'requested_users': _ru,
            'truncated_users': _tu,
            'truncated_stocks': _ts,
            'timestamp': datetime.now().isoformat()
        }
        return JSONResponse(status_code=207 if _partial else 200, content=_body)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"缓存预热失败: {e}")
        raise HTTPException(status_code=500, detail="缓存预热失败")

@app.delete("/api/hybrid/cache")
async def clear_hybrid_cache(request: Request):
    """
    清空混合推荐引擎缓存
    
    返回：
        dict: 清空结果
    """
    if _owner_id(request) is not None:
        raise HTTPException(status_code=403, detail="清空全局缓存仅管理员")
    engine = await get_hybrid_engine()
    if not engine:
        raise HTTPException(status_code=503, detail="混合推荐引擎不可用")
    # 清空缓存
    try:
        _cleared = await engine.clear_cache()
        if _cleared is not True:
            raise HTTPException(status_code=503, detail="缓存清空部分失败")
        return {
            'status': 'success',
            'message': '缓存清空成功',
            'timestamp': datetime.now().isoformat()
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"缓存清空失败: {e}")
        raise HTTPException(status_code=500, detail="缓存清空失败")

# 后续可扩展：用户认证、插件注册、WebHook等


def main():
    if _default_key_warning:
        import sys
        print("WARNING: HIKYUU_API_KEY not set; auto-generated key not printed. Set env for production.", file=sys.stderr)
        print("Set HIKYUU_API_KEY environment variable for production use.", file=sys.stderr)
    # 批次4: 默认仅回环, 对外暴露须显式 FACTOR_API_HOST=0.0.0.0
    uvicorn.run(app, host=os.environ.get("FACTOR_API_HOST", "127.0.0.1"),
                port=int(os.environ.get("FACTOR_API_PORT", "8000")))

if __name__ == "__main__":
    main()
