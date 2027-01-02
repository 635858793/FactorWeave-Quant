"""
增强熔断器系统

实现专业级的熔断器模式，提供多级降级策略、自适应阈值调整、
智能恢复机制等高级功能，确保交易系统的稳定性和可用性。

作者: FactorWeave-Quant团队
版本: 1.0
日期: 2024-09-17
"""

import time
import math
import threading
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional, Callable, Union
from dataclasses import dataclass, field
from enum import Enum
from collections import deque, defaultdict
import statistics

from loguru import logger


class CircuitState(Enum):
    """熔断器状态"""
    CLOSED = "closed"        # 关闭（正常）
    HALF_OPEN = "half_open"  # 半开（试探）
    OPEN = "open"            # 打开（熔断）


class FailureType(Enum):
    """故障类型"""
    TIMEOUT = "timeout"              # 超时
    CONNECTION_ERROR = "connection"  # 连接错误
    DATA_QUALITY = "data_quality"    # 数据质量问题
    RATE_LIMIT = "rate_limit"        # 频率限制
    SERVER_ERROR = "server_error"    # 服务器错误
    AUTH_ERROR = "auth_error"        # 鉴权/权限错误（确定性故障）
    UNKNOWN = "unknown"              # 未知错误


class DegradationLevel(Enum):
    """降级级别"""
    NONE = 0          # 无降级
    MINOR = 1         # 轻微降级
    MODERATE = 2      # 中等降级
    SEVERE = 3        # 严重降级
    CRITICAL = 4      # 关键降级


@dataclass
class FailureRecord:
    """故障记录"""
    timestamp: datetime
    failure_type: FailureType
    error_message: str
    response_time: float = 0.0
    severity: str = "medium"
    context: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        # iter213:error_message无截断进历史(1000条xMB级),截500
        self.error_message = str(self.error_message)[:500]


@dataclass
class CircuitBreakerConfig:
    """熔断器配置"""
    # 基本阈值
    failure_threshold: int = 5           # 失败阈值
    success_threshold: int = 3           # 成功阈值（半开状态）
    timeout_seconds: float = 60.0       # 熔断超时时间
    
    # 高级配置
    failure_rate_threshold: float = 0.5  # 失败率阈值
    slow_call_threshold: float = 5.0     # 慢调用阈值（秒）
    slow_call_rate_threshold: float = 0.3 # 慢调用率阈值
    minimum_calls: int = 10              # 最小调用数
    
    # 时间窗口
    window_size_seconds: int = 60        # 统计窗口大小
    half_open_max_calls: int = 5         # 半开状态最大调用数
    
    # 慢调用熔断开关（数据源下载类调用天然慢时应关闭，防误熔断）
    enable_slow_call_trip: bool = True
    # 计数窗口：>0 时失败率按最近 N 次调用计算（替代时间窗口，与路由层滑动窗口对齐）
    window_max_calls: int = 0
    # 限流故障冷却秒数（None=用 timeout_seconds）
    rate_limit_cooldown_seconds: Optional[float] = None
    # 半开预留过期秒数(iter190):None=按冷却/慢调用阈值推导;
    # 预留永不过期会卡死半开,过期回收名额
    half_open_reservation_ttl_seconds: Optional[float] = None

    # 自适应配置
    enable_adaptive_threshold: bool = True
    adaptive_factor: float = 0.1         # 自适应因子
    
    # 降级配置
    enable_degradation: bool = True
    degradation_levels: List[DegradationLevel] = field(
        default_factory=lambda: [DegradationLevel.MINOR, DegradationLevel.MODERATE, DegradationLevel.SEVERE, DegradationLevel.CRITICAL]
    )

    def __post_init__(self):
        import math as _math
        for _f in ('failure_threshold','success_threshold','timeout_seconds',
                   'failure_rate_threshold','slow_call_threshold',
                   'slow_call_rate_threshold','minimum_calls',
                   'window_size_seconds','half_open_max_calls','adaptive_factor'):
            _v = getattr(self, _f)
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not _math.isfinite(_v) or _v <= 0:
                raise ValueError(f"熔断配置非法(NaN/Inf/非正永不触发): {_f}={_v!r}")
        for _f in ('failure_rate_threshold','slow_call_rate_threshold'):
            if not (0 < getattr(self, _f) <= 1):
                raise ValueError(f"熔断配置非法: {_f}={getattr(self,_f)!r}")
        from core.bool_parsing import (
            strict_bool as _sb, is_valid_bool_value as _ivb_cb)
        for _f in ('enable_slow_call_trip','enable_adaptive_threshold','enable_degradation'):
            # 非法布尔('yes'/'2'/2/'garbage'/'on')不得静默变
            # False 关保护(iter223):构造期先验非法 raise,
            # 合法口径与全仓一致(bool/0/1/'true'/'false'/'1'/'0')
            if not _ivb_cb(getattr(self, _f)):
                raise ValueError(
                    f"熔断开关须合法布尔: {_f}={getattr(self, _f)!r}")
            setattr(self, _f, _sb(getattr(self, _f)))
        if isinstance(self.window_max_calls,bool) or not isinstance(self.window_max_calls,int) or self.window_max_calls < 0:
            raise ValueError(f"熔断配置非法: window_max_calls={self.window_max_calls!r}")
        if self.rate_limit_cooldown_seconds is not None and (isinstance(self.rate_limit_cooldown_seconds,bool) or not isinstance(self.rate_limit_cooldown_seconds,(int,float)) or not _math.isfinite(self.rate_limit_cooldown_seconds) or self.rate_limit_cooldown_seconds < 0):
            raise ValueError(f"熔断配置非法: rate_limit_cooldown={self.rate_limit_cooldown_seconds!r}")
        for _f in ('half_open_max_calls','success_threshold','failure_threshold','minimum_calls'):
            _v=getattr(self,_f)
            if isinstance(_v,float) and not _v.is_integer():
                raise ValueError(f"熔断配置整数阈值拒绝小数截断: {_f}={_v!r}")
            # iter213:整数阈值无上限=永不熔断/永不恢复,封顶10000
            # (窗口deque上限同为10000,minimum_calls超窗永不达标)
            if _v > 10000:
                raise ValueError(f"熔断配置整数阈值超上限10000: {_f}={_v!r}")
        if self.window_max_calls > 0 and self.minimum_calls > self.window_max_calls:
            raise ValueError(
                f"minimum_calls({self.minimum_calls})超计数窗口"
                f"window_max_calls({self.window_max_calls})永不达标")
        self.half_open_max_calls = max(int(self.half_open_max_calls), int(self.success_threshold), 1)
        for _f in ('timeout_seconds','slow_call_threshold','window_size_seconds'):
            if getattr(self,_f) > 86400*30:
                raise ValueError(f"熔断配置时长超上限30天: {_f}={getattr(self,_f)!r}")
        if self.rate_limit_cooldown_seconds is not None and self.rate_limit_cooldown_seconds > 86400*30:
            raise ValueError('熔断限流冷却超上限30天')
        _ttl = self.half_open_reservation_ttl_seconds
        if _ttl is not None and (isinstance(_ttl, bool)
                or not isinstance(_ttl, (int, float))
                or not _math.isfinite(_ttl) or _ttl <= 0 or _ttl > 86400*30):
            raise ValueError(f'半开预留TTL非法: {_ttl!r}')
        # iter178 配置域不全
        if self.adaptive_factor > 10:
            raise ValueError(f"adaptive_factor超上限10: {self.adaptive_factor!r}")
        # iter217:window_max_calls 直接用作 deque.maxlen,与其它整数
        # 阈值同口径封顶10000,超限构造期拒绝(原1000000可无界占内存)
        if self.window_max_calls > 10000:
            raise ValueError(f"window_max_calls超上限10000: {self.window_max_calls!r}")
        if not isinstance(self.degradation_levels,(list,tuple)) or any(not isinstance(x,DegradationLevel) for x in self.degradation_levels):
            raise ValueError('degradation_levels须DegradationLevel列表')


@dataclass
class CircuitBreakerMetrics:
    """熔断器指标"""
    total_calls: int = 0
    successful_calls: int = 0
    failed_calls: int = 0
    slow_calls: int = 0
    
    current_failure_rate: float = 0.0
    current_slow_call_rate: float = 0.0
    # iter216:无有效样本为 None,不报假零冒充瞬时响应
    average_response_time: Optional[float] = None
    valid_response_time_count: int = 0
    
    state_changes: int = 0
    last_state_change: Optional[datetime] = None
    total_downtime: timedelta = timedelta(0)
    
    # 故障类型统计
    failure_by_type: Dict[FailureType, int] = field(default_factory=lambda: defaultdict(int))


def _validate_breaker_name(name) -> str:
    """熔断器名称须非空字符串(strip 后登记,None/True/'' 拒绝)。"""
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f'熔断器名称须非空字符串: {name!r}')
    return name.strip()


class EnhancedCircuitBreaker:
    """
    增强熔断器
    
    提供专业级的熔断器功能，包括多级降级、自适应阈值、智能恢复等
    """
    
    def __init__(self, name: str, config: CircuitBreakerConfig = None):
        """
        初始化增强熔断器
        
        Args:
            name: 熔断器名称
            config: 熔断器配置
        """
        self.name = _validate_breaker_name(name)
        import copy as _cp; self.config = _cp.deepcopy(config) if config is not None else CircuitBreakerConfig(); self.config.__post_init__()
        
        # 状态管理
        self.state = CircuitState.CLOSED
        self.last_failure_time = None
        self.half_open_calls = 0
        self.consecutive_successes = 0
        self.consecutive_failures = 0
        self._generation = 0  # 世代:状态迁移/reset递增,陈旧在途完成不驱动新世代
        self._half_open_reserved = 0
        self._anon_tokens = []  # (token_id,世代,线程id,过期monotonic) 预留
        self._reservations = {}  # token_id -> (世代,过期monotonic) 全部半开预留
        self._tls = threading.local()
        self._token_seq = 0
        
        # 指标和历史
        self.metrics = CircuitBreakerMetrics()
        self.failure_history: deque = deque(maxlen=1000)
        self.call_history: deque = deque(maxlen=1000)
        
        # 冷却覆盖（force_open/限流时设置，恢复后清除）
        self._cooldown_override: Optional[float] = None
        # 计数窗口结果 (success, slow)，window_max_calls>0 时启用
        self._recent_results: deque = deque(
            maxlen=self.config.window_max_calls if self.config.window_max_calls > 0 else 1000)

        # 时间窗口统计
        self.window_calls: deque = deque(maxlen=10000)
        self.window_failures: deque = deque(maxlen=10000)
        self.window_slow_calls: deque = deque(maxlen=10000)
        # 单事件流为窗口真相源:三deque分别cap会让旧失败永不淘汰
        # (全成功后失败率仍1.0),淘汰须按事件同步三视图
        self._window_events: deque = deque(maxlen=10000)
        
        # 降级管理
        self.current_degradation_level = DegradationLevel.NONE
        self.degradation_handlers: Dict[DegradationLevel, Callable] = {}
        
        # 自适应阈值
        self.adaptive_failure_threshold = self.config.failure_threshold
        self.adaptive_timeout = self.config.timeout_seconds
        
        # 线程安全
        self._lock = threading.RLock()
        
        # 事件回调
        self.state_change_callbacks: List[Callable] = []
        self.failure_callbacks: List[Callable] = []
        
        self.logger = logger.bind(circuit_breaker=name)
        self.logger.info(f"增强熔断器初始化: {name}")
    
    def call(self, func: Callable, *args, **kwargs):
        """执行受保护的调用（执行期间不持有锁，避免慢调用阻塞状态查询/其他调用）"""
        with self._lock:
            if not self._can_proceed():
                self._handle_circuit_open()
                raise CircuitBreakerOpenException(
                    f"熔断器 {self.name} 处于打开状态，降级级别: {self.current_degradation_level.name}"
                )
            _gen = self._generation
            _reserved = self.state == CircuitState.HALF_OPEN
            _res_id = self._new_reservation_locked()[0] if _reserved else None
        start_time = time.time()
        call_record = {"timestamp": datetime.now(), "start_time": start_time}
        try:
            result = func(*args, **kwargs)
            import inspect as _ins
            if _ins.isgenerator(result) or _ins.isasyncgen(result):
                _close = getattr(result, 'close', None)
                if callable(_close):
                    try: _close()
                    except Exception: pass
                raise TypeError("call() 收到生成器结果,未执行不记成功")
            if _ins.isawaitable(result):
                # 未 await 的协程不是成功:关闭防警告,记失败并指路 async_call
                _close = getattr(result, 'close', None)
                if callable(_close):
                    _close()
                raise TypeError("call() 收到 awaitable 结果,请用 async_call()")
        except BaseException as e:
            try:
                with self._lock:
                    self._record_failure(e, time.time() - start_time, call_record, _reserved=_reserved, _generation=_gen, _reservation_id=_res_id)
            except Exception as _rec_exc:
                self.last_record_error = str(_rec_exc)
                logger.error(f"熔断失败记录异常(不掩盖原异常): {_rec_exc}")
            raise
        # 失败回执(False/'false'/error/status=failed/degraded)记 failure,
        # 但原样返回不翻转业务;无标记载荷/None 算成功。
        _receipt_ok = __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
            result, none_ok=True, payload_ok=True)
        try:
            with self._lock:
                if _receipt_ok:
                    self._record_success(time.time() - start_time, call_record, _reserved=_reserved, _generation=_gen, _reservation_id=_res_id)
                else:
                    self._record_failure(
                        RuntimeError(f'failure receipt: {result!r}'[:500]),
                        time.time() - start_time, call_record,
                        _reserved=_reserved, _generation=_gen, _reservation_id=_res_id)
        except Exception as _rec_exc:
            # 记录异常不翻转业务成败防重试双执行
            self.last_record_error = str(_rec_exc)
            logger.error(f"熔断结果记录异常(业务结果不翻转): {_rec_exc}")
        return result

    def async_call(self, async_func: Callable, *args, **kwargs):
        """异步调用支持（执行期间不持有锁）"""
        async def protected_async_call():
            with self._lock:
                if not self._can_proceed():
                    self._handle_circuit_open()
                    raise CircuitBreakerOpenException(f"熔断器 {self.name} 处于打开状态")
                _gen = self._generation
                _reserved = self.state == CircuitState.HALF_OPEN
                _res_id = self._new_reservation_locked()[0] if _reserved else None
            start_time = time.time()
            call_record = {"timestamp": datetime.now(), "start_time": start_time}
            try:
                result = await async_func(*args, **kwargs)
            except BaseException as e:
                try:
                    with self._lock:
                        self._record_failure(e, time.time() - start_time, call_record, _reserved=_reserved, _generation=_gen, _reservation_id=_res_id)
                except Exception as _rec_exc:
                    self.last_record_error = str(_rec_exc)
                    logger.error(f"熔断失败记录异常(不掩盖原异常): {_rec_exc}")
                raise
            _receipt_ok = __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(
                result, none_ok=True, payload_ok=True)
            try:
                with self._lock:
                    if _receipt_ok:
                        self._record_success(time.time() - start_time, call_record, _reserved=_reserved, _generation=_gen, _reservation_id=_res_id)
                    else:
                        self._record_failure(
                            RuntimeError(f'failure receipt: {result!r}'[:500]),
                            time.time() - start_time, call_record,
                            _reserved=_reserved, _generation=_gen, _reservation_id=_res_id)
            except Exception as _rec_exc:
                self.last_record_error = str(_rec_exc)
                logger.error(f"熔断结果记录异常(业务结果不翻转): {_rec_exc}")
            return result
        return protected_async_call()

    def _cooldown_seconds(self) -> float:
        import math as _m
        _v=self._cooldown_override if getattr(self,'_cooldown_override',None) is not None else getattr(self,'adaptive_timeout',60)
        if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v):
            return float(86400*30)
        return min(max(float(_v),0.0),float(86400*30))

    def _reservation_ttl(self) -> float:
        _ttl = getattr(self.config, 'half_open_reservation_ttl_seconds', None)
        if isinstance(_ttl, (int, float)) and not isinstance(_ttl, bool) \
                and math.isfinite(_ttl) and _ttl > 0:
            return float(_ttl)
        _slow = getattr(self.config, 'slow_call_threshold', 5.0)
        _slow = float(_slow) if isinstance(_slow, (int, float)) \
            and not isinstance(_slow, bool) and math.isfinite(_slow) and _slow > 0 else 5.0
        return max(self._cooldown_seconds(), 4.0 * _slow, 0.001)

    def _new_reservation_locked(self):
        """登记半开预留(iter190):带世代+过期,调用方须持锁"""
        if not hasattr(self, '_reservations'):
            self._reservations = {}
        self._token_seq = getattr(self, '_token_seq', 0) + 1
        _seq = self._token_seq
        _deadline = time.monotonic() + self._reservation_ttl()
        self._reservations[_seq] = (self._generation, _deadline)
        self.half_open_calls += 1
        self._half_open_reserved = getattr(self, '_half_open_reserved', 0) + 1
        return _seq, _deadline

    def _expire_reservations_locked(self):
        """过期回收(iter190):当前世代过期预留归还名额,陈旧世代
        只清登记不扣新周期计数;调用方须持锁"""
        _res = getattr(self, '_reservations', None)
        if not _res:
            return
        _now = time.monotonic()
        _expired = [_seq for _seq, (_gen, _dl) in list(_res.items())
                    if _dl <= _now]
        for _seq in _expired:
            _gen, _ = _res.pop(_seq)
            if _gen == self._generation and self.state == CircuitState.HALF_OPEN:
                self._half_open_reserved = max(
                    0, getattr(self, '_half_open_reserved', 0) - 1)
                self.half_open_calls = max(0, self.half_open_calls - 1)
        if _expired and getattr(self, '_anon_tokens', None):
            _exp = set(_expired)
            self._anon_tokens = [
                _t for _t in self._anon_tokens
                if not (isinstance(_t, tuple) and _t and _t[0] in _exp)]

    def _consume_reservation_locked(self, _seq, _gen) -> bool:
        """消费预留:同世代且未过期才扣计数,陈旧/过期不偷新名额"""
        self._expire_reservations_locked()
        _res = getattr(self, '_reservations', {})
        _entry = _res.pop(_seq, None) if _seq is not None else None
        if _entry is not None and _entry[0] == _gen == self._generation:
            self._half_open_reserved = max(
                0, getattr(self, '_half_open_reserved', 0) - 1)
            return True
        return False

    def _clear_reservations_locked(self):
        self._anon_tokens = []
        self._reservations = {}
        self._half_open_reserved = 0

    def _can_proceed(self) -> bool:
        """检查是否可以继续执行"""
        self._expire_reservations_locked()
        current_time = datetime.now()
        
        if self.state == CircuitState.CLOSED:
            return True
        elif self.state == CircuitState.OPEN:
            # 检查是否应该转换到半开状态
            if (self.last_failure_time and 
                current_time - self.last_failure_time >= timedelta(seconds=self._cooldown_seconds())):
                self._transition_to_half_open()
                return True
            return False
        elif self.state == CircuitState.HALF_OPEN:
            if self.half_open_calls < self.config.half_open_max_calls:
                return True
            # 名额耗尽且无在途预留:冷却后再试探,不永久卡死
            if getattr(self, '_half_open_reserved', 0) <= 0 and self.last_failure_time and \
                    current_time - self.last_failure_time >= timedelta(seconds=self._cooldown_seconds()):
                # 新试探周期(iter190):世代递增+清token,陈旧release失效
                self._generation += 1
                self._clear_reservations_locked()
                self.half_open_calls = 0
                self.last_failure_time = current_time
                return True
            return False
        
        return False
    
    def _record_success(self, response_time: float, call_record: Dict, _reserved: bool = False, _generation=None, _reservation_id=None) -> None:
        """记录成功调用;response_time 非法(NaN/负/bool)记 None+degraded,
        不存 0.0 冒充瞬时响应"""
        if isinstance(response_time,bool) or not isinstance(response_time,(int,float)) or not math.isfinite(response_time) or response_time<0:
            response_time = None
            self.invalid_response_time_count = getattr(
                self, 'invalid_response_time_count', 0) + 1
        _stale = _generation is not None and _generation != self._generation
        if _reserved and _reservation_id is not None:
            # 过期/陈旧预留完成不扣新名额、不驱动状态(iter190)
            if not self._consume_reservation_locked(_reservation_id, _generation):
                _stale = True
        elif _reserved and not _stale:
            self._half_open_reserved = max(0, getattr(self,'_half_open_reserved',0)-1)
        current_time = datetime.now()
        self.metrics.total_calls += 1
        self.metrics.successful_calls += 1
        if not _stale and not (self.state == CircuitState.HALF_OPEN and not _reserved):
            self.consecutive_successes += 1
            self.consecutive_failures = 0
        
        # 更新响应时间(None 未评估不进 EMA)
        if response_time is not None:
            self._update_average_response_time(response_time)
        # 检查是否是慢调用(未知不冒充快,slow=False 且 degraded 计数披露)
        _slow = response_time is not None \
            and response_time > self.config.slow_call_threshold
        if _slow:
            self.metrics.slow_calls += 1
        self._append_window_event(current_time, True, _slow)
        self.call_history.append({
            **call_record,
            "success": True,
            "response_time": response_time,
            "end_time": time.time()
        })
        
        self._recent_results.append((True, _slow))

        if _stale:
            self._cleanup_window_data(); self._update_rates(); return
        # 状态转换逻辑（call() 路径已在预留时计数，公开 record_success 路径在此计数）
        if self.state == CircuitState.HALF_OPEN:
            # 无预留的公开record不得推进半开恢复(防偷名额/假探针关断)
            if _reserved and self.consecutive_successes >= self.config.success_threshold:
                self._transition_to_closed()
        
        # 清理窗口数据
        self._cleanup_window_data()
        
        # 更新速率统计
        self._update_rates()
        
        # 自适应阈值调整
        if self.state == CircuitState.CLOSED:
            self._check_circuit_breaker_conditions()
        if self.config.enable_adaptive_threshold:
            self._adapt_thresholds()
    
    def _record_failure(self, exception: Exception, response_time: float, call_record: Dict, _reserved: bool = False, _generation=None, _reservation_id=None) -> None:
        if isinstance(response_time,bool) or not isinstance(response_time,(int,float)) or not math.isfinite(response_time) or response_time<0:
            response_time = None
            self.invalid_response_time_count = getattr(
                self, 'invalid_response_time_count', 0) + 1
        _stale = _generation is not None and _generation != self._generation
        if _reserved and _reservation_id is not None:
            # 过期/陈旧预留完成不扣新名额、不驱动状态(iter190)
            if not self._consume_reservation_locked(_reservation_id, _generation):
                _stale = True
        elif _reserved and not _stale:
            self._half_open_reserved = max(0, getattr(self,'_half_open_reserved',0)-1)
        """记录失败调用"""
        current_time = datetime.now()
        
        # 分析故障类型
        failure_type = self._classify_failure(exception)
        
        # 创建故障记录
        failure_record = FailureRecord(
            timestamp=current_time,
            failure_type=failure_type,
            error_message=str(exception),
            response_time=response_time,
            severity=self._determine_failure_severity(exception, failure_type),
            context={
                "exception_type": type(exception).__name__,
                "response_time": response_time
            }
        )
        
        # 更新指标
        self.metrics.total_calls += 1
        self.metrics.failed_calls += 1
        if response_time is not None:
            self._update_average_response_time(response_time)
        self.metrics.failure_by_type[failure_type] += 1
        if not _stale:
            self.consecutive_failures += 1
            self.consecutive_successes = 0
            self.last_failure_time = current_time
        
        # 添加到历史记录
        self.failure_history.append(failure_record)
        self._append_window_event(
            current_time, False,
            response_time is not None
            and response_time > self.config.slow_call_threshold)
        
        self.call_history.append({
            **call_record,
            "success": False,
            "response_time": response_time,
            "error": str(exception)[:500],
            "failure_type": failure_type.value,
            "end_time": time.time()
        })
        
        self._recent_results.append(
            (False, response_time is not None
             and response_time > self.config.slow_call_threshold))

        # 清理窗口数据
        self._cleanup_window_data()

        # 更新速率统计
        self._update_rates()

        if _stale:
            self._trigger_failure_callbacks(failure_record); return
        # 半开试探失败立即重新熔断
        if self.state == CircuitState.HALF_OPEN:
            self._transition_to_open(f"半开试探失败: {failure_type.value}")
        else:
            # 检查是否需要熔断
            self._check_circuit_breaker_conditions()
        
        # 触发故障回调
        self._trigger_failure_callbacks(failure_record)
        
        # 自适应阈值调整
        if self.config.enable_adaptive_threshold:
            self._adapt_thresholds()
    
    @staticmethod
    def classify_failure(exception) -> FailureType:
        """分类故障（异常对象或错误字符串均可）。

        DATA_QUALITY（空数据/无此标的/参数问题）是业务性失败，
        不应按确定性故障快速熔断整个数据源；RATE_LIMIT/AUTH/
        CONNECTION/TIMEOUT/SERVER 为源级故障。
        """
        if exception is None:
            return FailureType.UNKNOWN
        status = getattr(exception, "status_code", None)
        if status is None:
            resp = getattr(exception, "response", None)
            status = getattr(resp, "status_code", None) if resp is not None else None
        if status == 429:
            return FailureType.RATE_LIMIT
        if status in (401, 403):
            return FailureType.AUTH_ERROR
        if isinstance(status, int) and status >= 500:
            return FailureType.SERVER_ERROR
        if hasattr(exception, 'quality_score'):
            return FailureType.DATA_QUALITY
        name = type(exception).__name__.lower() if not isinstance(exception, str) else ""
        msg = str(exception).lower()
        if "timeout" in name or "timeout" in msg or "timed out" in msg or "超时" in msg:
            return FailureType.TIMEOUT
        if ("rate" in msg and "limit" in msg) or "429" in msg or "too many requests" in msg or "限流" in msg or "频率" in msg:
            return FailureType.RATE_LIMIT
        if "unauthorized" in msg or "forbidden" in msg or "401" in msg or "403" in msg or "鉴权" in msg or "权限" in msg:
            return FailureType.AUTH_ERROR
        # 注：泛化的 empty/空数据不算业务性失败（源被封时也返回空，R279 要求其计入快速熔断）；
        # 只有明确指向标的/参数问题的错误才豁免。
        if any(k in msg for k in ("not found", "invalid symbol", "invalid parameter",
                                  "no such symbol", "标的不存在", "股票不存在", "代码不存在",
                                  "参数错误", "数据质量", "quality")):
            return FailureType.DATA_QUALITY
        if "connection" in name or "connection" in msg or "connect" in msg or "连接" in msg:
            return FailureType.CONNECTION_ERROR
        if "server" in msg or "502" in msg or "503" in msg or "504" in msg:
            return FailureType.SERVER_ERROR
        return FailureType.UNKNOWN

    def _classify_failure(self, exception: Exception) -> FailureType:
        return self.classify_failure(exception)

    def _determine_failure_severity(self, exception: Exception, failure_type: FailureType) -> str:
        """确定故障严重程度"""
        # 根据故障类型和异常内容确定严重程度
        if failure_type == FailureType.CONNECTION_ERROR:
            return "high"
        elif failure_type == FailureType.TIMEOUT:
            return "medium"
        elif failure_type == FailureType.DATA_QUALITY:
            return "medium"
        elif failure_type == FailureType.RATE_LIMIT:
            return "low"
        else:
            return "medium"
    
    def _check_circuit_breaker_conditions(self) -> None:
        """检查熔断器条件：连续失败不受最小样本数门控（否则低流量源永不熔断），
        失败率/慢调用率需达到最小样本数防小样本误熔断。"""
        if self.state == CircuitState.OPEN:
            return
        if self.consecutive_failures >= self.adaptive_failure_threshold:
            self._transition_to_open(f"连续失败数过多: {self.consecutive_failures}")
            return
        sample = len(self._recent_results) if self.config.window_max_calls > 0 else len(self.window_calls)
        if sample < self.config.minimum_calls:
            return
        if self.metrics.current_failure_rate >= self.config.failure_rate_threshold:
            self._transition_to_open(f"失败率过高: {self.metrics.current_failure_rate:.2%}")
            return
        if (self.config.enable_slow_call_trip
                and self.metrics.current_slow_call_rate >= self.config.slow_call_rate_threshold):
            self._transition_to_open(f"慢调用率过高: {self.metrics.current_slow_call_rate:.2%}")
            return

    def _transition_to_open(self, reason: str) -> None:
        """转换到打开状态"""
        if self.state != CircuitState.OPEN:
            previous_state = self.state
            self.state = CircuitState.OPEN
            self._generation += 1
            self._clear_reservations_locked()  # 迁移清token/TLS失效(iter190)
            self.half_open_calls = 0
            self.metrics.state_changes += 1
            self.metrics.last_state_change = datetime.now()
            
            # 设置降级级别
            self._determine_degradation_level()
            
            self.logger.warning(f"熔断器打开: {reason}")
            self._trigger_state_change_callbacks(previous_state, CircuitState.OPEN, reason)
    
    def _transition_to_half_open(self) -> None:
        """转换到半开状态"""
        if self.state != CircuitState.HALF_OPEN:
            previous_state = self.state
            self.state = CircuitState.HALF_OPEN
            self._generation += 1
            self._clear_reservations_locked()  # 迁移清token/TLS失效(iter190)
            self.half_open_calls = 0
            self.consecutive_successes = 0
            self.metrics.state_changes += 1
            self.metrics.last_state_change = datetime.now()
            
            # 降级到较低级别
            self._reduce_degradation_level()
            
            self.logger.info("熔断器转换到半开状态")
            self._trigger_state_change_callbacks(previous_state, CircuitState.HALF_OPEN, "超时恢复")
    
    def _clear_rate_window(self) -> None:
        """清零速率窗口(时间窗+计数窗):恢复后旧失败率不得立刻重开熔断。
        历史 failure/call_history 与累计 metrics 保留,只清速率判定窗口。"""
        self.window_calls.clear()
        self.window_failures.clear()
        self.window_slow_calls.clear()
        if getattr(self, '_window_events', None) is not None:
            self._window_events.clear()
        self._recent_results.clear()
        self.metrics.current_failure_rate = 0.0
        self.metrics.current_slow_call_rate = 0.0

    def _transition_to_closed(self) -> None:
        """转换到关闭状态"""
        if self.state != CircuitState.CLOSED:
            previous_state = self.state
            self.state = CircuitState.CLOSED
            self._generation += 1
            self._clear_reservations_locked()  # 迁移清token/TLS失效(iter190)
            self.half_open_calls = 0
            self.consecutive_failures = 0
            self._cooldown_override = None
            self._clear_rate_window()
            self.metrics.state_changes += 1
            self.metrics.last_state_change = datetime.now()
            
            # 取消降级
            self.current_degradation_level = DegradationLevel.NONE
            
            self.logger.info("熔断器关闭，服务恢复正常")
            self._trigger_state_change_callbacks(previous_state, CircuitState.CLOSED, "服务恢复")
    
    def _determine_degradation_level(self) -> None:
        """确定降级级别"""
        if not self.config.enable_degradation:
            return
        
        # 基于故障率和类型确定降级级别
        if self.metrics.current_failure_rate >= 0.8:
            self.current_degradation_level = DegradationLevel.CRITICAL
        elif self.metrics.current_failure_rate >= 0.6:
            self.current_degradation_level = DegradationLevel.SEVERE
        elif self.metrics.current_failure_rate >= 0.4:
            self.current_degradation_level = DegradationLevel.MODERATE
        else:
            self.current_degradation_level = DegradationLevel.MINOR
        # 配置 degradation_levels 为允许集:计算等级封顶到允许集内最高档,配置真接线
        _allowed = [lv for lv in (self.config.degradation_levels or [])
                    if isinstance(lv, DegradationLevel) and lv.value <= self.current_degradation_level.value]
        self.current_degradation_level = max(_allowed, key=lambda lv: lv.value) if _allowed else DegradationLevel.NONE
        self.logger.info(f"设置降级级别: {self.current_degradation_level.name}")
    
    def _reduce_degradation_level(self) -> None:
        """降低降级级别"""
        if self.current_degradation_level.value > 0:
            new_level = DegradationLevel(self.current_degradation_level.value - 1)
            self.current_degradation_level = new_level
            self.logger.info(f"降级级别降低到: {new_level.name}")
    
    def _handle_circuit_open(self) -> None:
        """处理熔断器打开状态"""
        # 执行降级处理
        if self.current_degradation_level in self.degradation_handlers:
            try:
                handler = self.degradation_handlers[self.current_degradation_level]
                if self._close_unawaited(handler()):
                    self.logger.error("降级处理器为async/生成器未执行,拒绝冒充已降级")
            except Exception as e:
                self.logger.error(f"降级处理器执行失败: {e}")
    
    def _append_window_event(self, ts, ok: bool, slow: bool) -> None:
        """窗口单事件流追加:满时淘汰最旧事件并同步三视图。"""
        ev = getattr(self, '_window_events', None)
        if ev is None:
            ev = self._window_events = deque(maxlen=10000)
        if len(ev) >= 10000:
            _old_ts, _old_ok, _old_slow = ev.popleft()
            if self.window_calls:
                self.window_calls.popleft()
            if not _old_ok and self.window_failures:
                self.window_failures.popleft()
            if _old_slow and self.window_slow_calls:
                self.window_slow_calls.popleft()
        ev.append((ts, ok, slow))
        self.window_calls.append(ts)
        if not ok:
            self.window_failures.append(ts)
        if slow:
            self.window_slow_calls.append(ts)

    def _cleanup_window_data(self) -> None:
        """清理窗口数据"""
        current_time = datetime.now()
        window_start = current_time - timedelta(seconds=self.config.window_size_seconds)
        
        # 清理过期的窗口数据
        _ev = getattr(self, '_window_events', None)
        if _ev is not None:
            while _ev and _ev[0][0] < window_start:
                _ts, _ok, _slow = _ev.popleft()
                if self.window_calls:
                    self.window_calls.popleft()
                if not _ok and self.window_failures:
                    self.window_failures.popleft()
                if _slow and self.window_slow_calls:
                    self.window_slow_calls.popleft()
        else:
            while self.window_calls and self.window_calls[0] < window_start:
                self.window_calls.popleft()
            while self.window_failures and self.window_failures[0] < window_start:
                self.window_failures.popleft()
            while self.window_slow_calls and self.window_slow_calls[0] < window_start:
                self.window_slow_calls.popleft()
    
    def _update_rates(self) -> None:
        """更新速率统计"""
        if self.config.window_max_calls > 0:
            n = len(self._recent_results)
            if n:
                self.metrics.current_failure_rate = sum(1 for ok, _ in self._recent_results if not ok) / n
                self.metrics.current_slow_call_rate = sum(1 for _, slow in self._recent_results if slow) / n
            else:
                self.metrics.current_failure_rate = 0.0
                self.metrics.current_slow_call_rate = 0.0
            return
        window_call_count = len(self.window_calls)
        
        if window_call_count > 0:
            # 计算失败率
            window_failure_count = len(self.window_failures)
            self.metrics.current_failure_rate = window_failure_count / window_call_count
            
            # 计算慢调用率
            window_slow_call_count = len(self.window_slow_calls)
            self.metrics.current_slow_call_rate = window_slow_call_count / window_call_count
        else:
            self.metrics.current_failure_rate = 0.0
            self.metrics.current_slow_call_rate = 0.0
    
    def _update_average_response_time(self, response_time: float) -> None:
        """更新平均响应时间;非有限/负/bool不进EMA;首个有效样本
        直接定均值(此前非法样本不以0稀释),无有效样本保持None。"""
        import math as _m
        if isinstance(response_time, bool) or not isinstance(response_time, (int, float)) \
                or not _m.isfinite(response_time) or response_time < 0:
            return
        _cnt = getattr(self.metrics, 'valid_response_time_count', 0)
        if _cnt == 0 or self.metrics.average_response_time is None:
            self.metrics.average_response_time = float(response_time)
        else:
            alpha = 0.1
            self.metrics.average_response_time = (
                alpha * response_time + (1 - alpha) * self.metrics.average_response_time
            )
        self.metrics.valid_response_time_count = _cnt + 1

    def _adapt_thresholds(self) -> None:
        """自适应阈值调整"""
        if not self.config.enable_adaptive_threshold:
            return
        
        # 基于历史性能调整阈值
        if len(self.call_history) >= 50:
            recent_calls = list(self.call_history)[-50:]
            success_rate = sum(1 for call in recent_calls if call.get("success") is True) / len(recent_calls)
            
            # 根据成功率调整失败阈值
            if success_rate > 0.9:
                # 性能良好，可以提高容忍度
                self.adaptive_failure_threshold = min(
                    self.config.failure_threshold * 1.5,
                    self.adaptive_failure_threshold * (1 + self.config.adaptive_factor)
                )
            elif success_rate < 0.7:
                # 性能较差，降低容忍度
                self.adaptive_failure_threshold = max(
                    self.config.failure_threshold * 0.5,
                    self.adaptive_failure_threshold * (1 - self.config.adaptive_factor)
                )
            
            # 调整超时时间
            _succ_times = [call.get("response_time") for call in recent_calls
                           if call.get("success") is True
                           and isinstance(call.get("response_time"), (int, float))
                           and not isinstance(call.get("response_time"), bool)]
            avg_response_time = statistics.mean(_succ_times) if _succ_times else self.config.timeout_seconds
            
            if avg_response_time > 0:
                self.adaptive_timeout = min(
                    self.config.timeout_seconds * 10,
                    max(self.config.timeout_seconds, avg_response_time * 1.5)
                )
    
    @staticmethod
    def _is_async_callable(fn) -> bool:
        import inspect as _ins_cb
        _f = fn
        while hasattr(_f, 'func'):
            _f = _f.func
        return (_ins_cb.iscoroutinefunction(_f)
                or _ins_cb.isasyncgenfunction(_f)
                or _ins_cb.isgeneratorfunction(_f))

    @staticmethod
    def _close_unawaited(result) -> bool:
        import inspect as _ins_cb
        if _ins_cb.isawaitable(result) or hasattr(result, '__next__') \
                or hasattr(result, '__anext__'):
            _close = getattr(result, 'close', None)
            if callable(_close):
                try:
                    _close()
                except Exception:
                    pass
            return True
        return False

    def _trigger_state_change_callbacks(self, from_state: CircuitState,
                                      to_state: CircuitState, reason: str) -> None:
        """触发状态变更回调;async 回调不 await 即未执行,显式报错不假报"""
        for callback in list(self.state_change_callbacks):
            try:
                if self._close_unawaited(
                        callback(self.name, from_state, to_state, reason)):
                    self.logger.error("状态变更回调为async/生成器未执行,拒绝冒充已通知")
            except Exception as e:
                self.logger.error(f"状态变更回调执行失败: {e}")
    
    def _trigger_failure_callbacks(self, failure_record: FailureRecord) -> None:
        """触发故障回调"""
        for callback in list(self.failure_callbacks):
            try:
                if self._close_unawaited(callback(self.name, failure_record)):
                    self.logger.error("故障回调为async/生成器未执行,拒绝冒充已通知")
            except Exception as e:
                self.logger.error(f"故障回调执行失败: {e}")
    
    # 公共接口方法
    def add_state_change_callback(self, callback: Callable) -> bool:
        """添加状态变更回调;非callable/async/超限返False披露"""
        if not callable(callback) or self._is_async_callable(callback) \
                or len(self.state_change_callbacks)>=128:
            return False
        if callback not in self.state_change_callbacks: self.state_change_callbacks.append(callback)
        return True

    def add_failure_callback(self, callback: Callable) -> bool:
        """添加故障回调;非callable/async/超限返False披露"""
        if not callable(callback) or self._is_async_callable(callback) \
                or len(self.failure_callbacks)>=128:
            return False
        if callback not in self.failure_callbacks: self.failure_callbacks.append(callback)
        return True

    def register_degradation_handler(self, level: DegradationLevel, handler: Callable) -> None:
        """注册降级处理器;先校验后写入,失败不留半注册(iter178)"""
        if not isinstance(level, DegradationLevel):
            raise TypeError(f'level须DegradationLevel枚举: {level!r}')
        if not callable(handler) or self._is_async_callable(handler):
            raise TypeError('handler须同步callable,async/生成器拒绝')
        self.degradation_handlers[level] = handler
        self.logger.info(f"注册降级处理器: {level.name}")
    
    def force_open(self, reason: str = "手动打开", cooldown_seconds: Optional[float] = None) -> None:
        """强制打开熔断器（确定性故障即时熔断，可指定冷却时长）"""
        if cooldown_seconds is not None:
            import math as _m
            if isinstance(cooldown_seconds,bool) or not isinstance(cooldown_seconds,(int,float)) or not _m.isfinite(float(cooldown_seconds)) or float(cooldown_seconds) < 0 or float(cooldown_seconds) > 86400*30:
                raise ValueError(f"cooldown非法: {cooldown_seconds!r}")
        with self._lock:
            self._generation += 1
            self._clear_reservations_locked()
            self.last_failure_time = datetime.now()
            # 每次 force_open 显式定冷却:未传清旧覆盖走默认,旧短冷却不得残留使手动熔断失效
            self._cooldown_override = float(cooldown_seconds) if cooldown_seconds is not None else None
            self._transition_to_open(reason)

    def peek_can_execute(self) -> bool:
        """纯查询:不迁移状态/不重置计数/不预留名额"""
        with self._lock:
            self._expire_reservations_locked()
            if self.state == CircuitState.CLOSED:
                return True
            if self.state == CircuitState.OPEN:
                return bool(self.last_failure_time and datetime.now() - self.last_failure_time >= timedelta(seconds=self._cooldown_seconds()))
            if self.state == CircuitState.HALF_OPEN:
                if self.half_open_calls < self.config.half_open_max_calls:
                    return True
                return bool(getattr(self,'_half_open_reserved',0) <= 0 and self.last_failure_time and datetime.now() - self.last_failure_time >= timedelta(seconds=self._cooldown_seconds()))
            return False

    def can_execute(self) -> bool:
        """是否放行;HALF_OPEN原子预留名额,并发询问不超半开限额"""
        with self._lock:
            if not self._can_proceed():
                return False
            if self.state == CircuitState.HALF_OPEN:
                if not hasattr(self,'_anon_tokens'): self._anon_tokens=[]
                if not hasattr(self,'_tls'): self._tls = threading.local()
                _seq, _deadline = self._new_reservation_locked()
                _tok = (_seq, self._generation, threading.get_ident(), _deadline)
                self._anon_tokens.append(_tok)
                _mine = getattr(self._tls, 'tokens', None)
                if _mine is None:
                    _mine = []; self._tls.tokens = _mine
                _mine.append(_tok)
            return True

    def release_reservation(self) -> None:
        """归还本线程同世代预留(iter190):陈旧token只丢弃,
        不扣新周期名额、不冒领他人。"""
        with self._lock:
            self._expire_reservations_locked()
            _mine = getattr(getattr(self,'_tls',None), 'tokens', None) or []
            toks = getattr(self,'_anon_tokens',[])
            while _mine:
                _tok = _mine.pop(0)
                _gen = _tok[1] if isinstance(_tok, tuple) and len(_tok) > 1 else None
                if _gen != self._generation or _tok not in toks:
                    continue  # 陈旧release不偷新名额
                toks.remove(_tok)
                if self._consume_reservation_locked(_tok[0], _gen):
                    self.half_open_calls = max(0, self.half_open_calls - 1)
                return

    def _pop_anon_token(self):
        """返回(世代,预留id);陈旧/过期token丢弃不消费(iter190)"""
        self._expire_reservations_locked()
        _mine = getattr(getattr(self,'_tls',None), 'tokens', None) or []
        toks = getattr(self,'_anon_tokens',[])
        while _mine:
            _tok = _mine.pop(0)
            if isinstance(_tok, tuple):
                if _tok in toks and len(_tok) > 1 and _tok[1] == self._generation:
                    toks.remove(_tok)
                    return (_tok[1], _tok[0])
                continue
            if _tok in toks:  # 存量int token兼容
                toks.remove(_tok)
                return (_tok, None)
        return None  # 无本线程预留不得消费他人token

    def record_success(self, response_time: float = 0.0) -> None:
        """记录一次成功（路由层等外部计数路径使用）"""
        with self._lock:
            _popped = self._pop_anon_token()
            if _popped is not None:
                _gen, _res_id = _popped
                self._record_success(response_time, {"timestamp": datetime.now()}, _reserved=True, _generation=_gen, _reservation_id=_res_id)
            elif self.state == CircuitState.OPEN:
                pass  # OPEN无预留success不稀释失败率刷绿
            else:
                self._record_success(response_time, {"timestamp": datetime.now()})

    def record_failure(self, error=None, response_time: float = 0.0) -> FailureType:
        """记录一次失败并返回故障分类（限流自动用限流冷却）"""
        exc = error if isinstance(error, BaseException) else RuntimeError(str(error)) if error else RuntimeError("unknown failure")
        failure_type = self.classify_failure(error if error is not None else exc)
        with self._lock:
            _was_open = self.state == CircuitState.OPEN
            _popped = self._pop_anon_token()
            if _popped is not None:
                _gen, _res_id = _popped
                self._record_failure(exc, response_time, {"timestamp": datetime.now()}, _reserved=True, _generation=_gen, _reservation_id=_res_id)
            else:
                # 无预留失败:HALF_OPEN/OPEN下不得驱动状态/延长冷却
                if self.state == CircuitState.OPEN:
                    pass
                elif self.state == CircuitState.HALF_OPEN:
                    self._record_failure(exc, response_time, {"timestamp": datetime.now()}, _generation=-1)
                else:
                    self._record_failure(exc, response_time, {"timestamp": datetime.now()})
            if (failure_type == FailureType.RATE_LIMIT
                    and self.config.rate_limit_cooldown_seconds is not None
                    and self.state == CircuitState.OPEN and not _was_open):
                # 仅本次失败新打开熔断时用限流冷却;已OPEN时伪造限流文本不得缩短/清零原冷却
                self._cooldown_override = float(self.config.rate_limit_cooldown_seconds)
        return failure_type
    
    def force_close(self, reason: str = "手动关闭") -> None:
        """强制关闭熔断器"""
        with self._lock:
            self._generation += 1
            self._clear_reservations_locked()
            self._half_open_reserved=0; self.half_open_calls=0
            self.consecutive_failures=0
            self._cooldown_override=None
            self._transition_to_closed()
            # 已 CLOSED 时 transition 为 no-op,force_close 仍须清窗口防旧失败率重开
            self._clear_rate_window()
            self.consecutive_failures=0
    
    def reset(self) -> None:
        """重置熔断器"""
        with self._lock:
            self._generation += 1
            self._clear_reservations_locked()
            self._half_open_reserved=0
            self.state = CircuitState.CLOSED
            self.metrics = CircuitBreakerMetrics()
            self.failure_history.clear()
            self.call_history.clear()
            self.window_calls.clear()
            self.window_failures.clear()
            self.window_slow_calls.clear()
            if getattr(self,'_window_events',None) is not None:
                self._window_events.clear()
            self.current_degradation_level = DegradationLevel.NONE
            self.consecutive_failures = 0
            self.consecutive_successes = 0
            self.half_open_calls = 0
            self.last_failure_time = None
            self._cooldown_override = None
            self._half_open_reserved = 0
            self._recent_results.clear()
            self.invalid_response_time_count = 0
            self.adaptive_failure_threshold = self.config.failure_threshold
            _t=self.config.timeout_seconds; self.adaptive_timeout = _t if isinstance(_t,(int,float)) and not isinstance(_t,bool) and _t==_t and abs(_t)!=float('inf') and 0<_t<=86400*30 else 86400*30

            self.logger.info("熔断器已重置")
    
    def get_state(self) -> CircuitState:
        """获取当前状态"""
        with self._lock:
            if self.state == CircuitState.OPEN:
                self._can_proceed()
        return self.state
    
    def get_metrics(self) -> CircuitBreakerMetrics:
        """获取指标(持锁深拷贝防撕裂/活引用毒化,iter190)"""
        import copy as _copy
        with self._lock:
            return _copy.deepcopy(self.metrics)
    
    def get_health_report(self) -> Dict[str, Any]:
        """获取健康报告"""
        with self._lock:
            self._cleanup_window_data(); self._update_rates()  # 窗口过期率先刷新不报陈旧
            if self.state == CircuitState.OPEN:
                self._can_proceed()  # 冷却已过迁移半开,不报陈旧OPEN
            return self._health_report_locked()
    def _health_report_locked(self) -> Dict[str, Any]:
        _invalid_rt = getattr(self, 'invalid_response_time_count', 0)
        return {
            "degraded": (f'invalid_response_time:{_invalid_rt}'
                         if _invalid_rt else None),
            "invalid_response_time_count": _invalid_rt,
            "name": self.name,
            "state": self.state.value,
            "degradation_level": self.current_degradation_level.value,
            "metrics": {
                "total_calls": self.metrics.total_calls,
                "success_rate": (
                    self.metrics.successful_calls / self.metrics.total_calls
                    if self.metrics.total_calls > 0 else None
                ),
                "failure_rate": self.metrics.current_failure_rate if self.metrics.total_calls > 0 else None,
                "slow_call_rate": self.metrics.current_slow_call_rate if self.metrics.total_calls > 0 else None,
                "average_response_time": (self.metrics.average_response_time if getattr(self.metrics, 'valid_response_time_count', 0) > 0 else None),
                "valid_response_time_count": getattr(self.metrics, 'valid_response_time_count', 0),
                "consecutive_failures": self.consecutive_failures,
                "state_changes": self.metrics.state_changes
            },
            "config": {
                "failure_threshold": self.adaptive_failure_threshold,
                "timeout_seconds": self.adaptive_timeout,
                "failure_rate_threshold": self.config.failure_rate_threshold,
                "slow_call_rate_threshold": self.config.slow_call_rate_threshold
            },
            "recent_failures": [
                {
                    "timestamp": record.timestamp.isoformat(),
                    "type": record.failure_type.value,
                    "message": record.error_message,
                    "severity": record.severity
                }
                for record in list(self.failure_history)[-5:]  # 最近5个故障
            ]
        }


class CircuitBreakerOpenException(Exception):
    """熔断器打开异常"""
    pass


class CircuitBreakerManager:
    """熔断器管理器"""
    
    def __init__(self):
        """初始化熔断器管理器"""
        self.circuit_breakers: Dict[str, EnhancedCircuitBreaker] = {}
        self._lock = threading.RLock()
        self.logger = logger.bind(module="CircuitBreakerManager")
    
    def get_or_create_circuit_breaker(self, name: str, 
                                    config: CircuitBreakerConfig = None) -> EnhancedCircuitBreaker:
        """获取或创建熔断器"""
        name = _validate_breaker_name(name)
        with self._lock:
            if name not in self.circuit_breakers:
                if len(self.circuit_breakers) >= 4096:
                    raise ValueError('熔断器登记超4096上限拒绝')
                self.circuit_breakers[name] = EnhancedCircuitBreaker(name, config)
                self.logger.info(f"创建新熔断器: {name}")
            elif config is not None and config != self.circuit_breakers[name].config:
                raise ValueError(f'熔断器 {name} 已存在且配置不一致,拒绝静默忽略新配置')
            return self.circuit_breakers[name]
    
    def get_circuit_breaker(self, name: str) -> Optional[EnhancedCircuitBreaker]:
        """获取熔断器"""
        return self.circuit_breakers.get(_validate_breaker_name(name))
    
    def get_all_health_reports(self) -> Dict[str, Dict[str, Any]]:
        """获取所有熔断器的健康报告"""
        with self._lock:
            _items = list(self.circuit_breakers.items())
        reports = {}
        for name, breaker in _items:
            reports[name] = breaker.get_health_report()
        return reports
    
    def reset_all(self) -> None:
        """重置所有熔断器"""
        with self._lock:
            for breaker in self.circuit_breakers.values():
                breaker.reset()
            self.logger.info("所有熔断器已重置")


# 全局熔断器管理器实例
_circuit_breaker_manager: Optional[CircuitBreakerManager] = None
_manager_lock = threading.Lock()


def get_circuit_breaker_manager() -> CircuitBreakerManager:
    """获取全局熔断器管理器"""
    global _circuit_breaker_manager
    if _circuit_breaker_manager is None:
        with _manager_lock:
            if _circuit_breaker_manager is None:
                _circuit_breaker_manager = CircuitBreakerManager()
    return _circuit_breaker_manager


def circuit_breaker(name: str, config: CircuitBreakerConfig = None):
    """
    熔断器装饰器
    
    Args:
        name: 熔断器名称
        config: 熔断器配置
    
    Returns:
        装饰器函数
    """
    _validate_breaker_name(name)  # 装饰期即拒绝垃圾名,不等首调
    def decorator(func):
        import inspect as _ins, functools as _ft
        if _ins.iscoroutinefunction(func):
            @_ft.wraps(func)
            async def awrapper(*args, **kwargs):
                manager = get_circuit_breaker_manager()
                breaker = manager.get_or_create_circuit_breaker(name, config)
                return await breaker.async_call(func, *args, **kwargs)
            return awrapper
        @_ft.wraps(func)
        def wrapper(*args, **kwargs):
            manager = get_circuit_breaker_manager()
            breaker = manager.get_or_create_circuit_breaker(name, config)
            return breaker.call(func, *args, **kwargs)
        return wrapper
    return decorator
