from loguru import logger
"""
策略基础框架 - 统一策略基类和接口规范

提供所有策略的基础接口和通用功能
"""

import pandas as pd
import numpy as np
from abc import ABC, abstractmethod
from typing import Dict, List, Any, Optional, Union, Tuple, Callable
from datetime import datetime
from enum import Enum
from dataclasses import dataclass, field
import json
import hashlib
import uuid
from pathlib import Path

from analysis.pattern_base import SignalType

try:
    from core.events import EventBus, get_event_bus
    EVENT_BUS_AVAILABLE = True
except ImportError:
    EVENT_BUS_AVAILABLE = False

# 导入模式管理框架
from core.trading.trading_mode import ModeAwareMixin, ModeContext, TradingMode


class StrategyType(Enum):
    """策略类型枚举"""
    TREND_FOLLOWING = "trend_following"      # 趋势跟踪
    MEAN_REVERSION = "mean_reversion"        # 均值回归
    MOMENTUM = "momentum"                    # 动量策略
    ARBITRAGE = "arbitrage"                  # 套利策略
    TECHNICAL = "technical"                  # 技术指标
    FUNDAMENTAL = "fundamental"              # 基本面
    QUANTITATIVE = "quantitative"            # 量化策略
    MACHINE_LEARNING = "machine_learning"    # 机器学习
    PATTERN = "pattern"                      # 形态识别
    CUSTOM = "custom"                        # 自定义策略

class StrategyStatus(Enum):
    """策略状态枚举"""
    INACTIVE = "inactive"        # 未激活
    ACTIVE = "active"           # 激活中
    RUNNING = "running"         # 运行中
    PAUSED = "paused"          # 暂停
    STOPPED = "stopped"        # 已停止
    ERROR = "error"            # 错误状态
    COMPLETED = "completed"    # 已完成

_STATUS_ALIASES = {
    'inactive': StrategyStatus.INACTIVE, 'disabled': StrategyStatus.INACTIVE,
    'active': StrategyStatus.ACTIVE, 'running': StrategyStatus.RUNNING,
    'paused': StrategyStatus.PAUSED, 'stopped': StrategyStatus.STOPPED,
    'terminated': StrategyStatus.STOPPED, 'killed': StrategyStatus.STOPPED,
    'error': StrategyStatus.ERROR, 'failed': StrategyStatus.ERROR,
    'completed': StrategyStatus.COMPLETED, 'complete': StrategyStatus.COMPLETED,
    'finished': StrategyStatus.COMPLETED, 'ended': StrategyStatus.COMPLETED,
    'done': StrategyStatus.COMPLETED,
}
_TERMINAL_STATUSES = frozenset({
    StrategyStatus.STOPPED, StrategyStatus.COMPLETED, StrategyStatus.ERROR})


IDENTITY_COLUMNS = ('code', 'symbol', 'stock_code', 'ts_code')


def data_identity_value(data):
    """单标的数据身份:任一身份列须全行同一合法值、跨列不冲突,
    返回首个身份列的原值(strip);无身份列/多值/冲突/非法返 None。
    信号 metadata 与引擎互核共用此口径,无身份不得冒充已知标的。"""
    try:
        if data is None or not hasattr(data, 'columns') or len(data) == 0:
            return None
        from core.symbol_identity import (
            is_valid_identity_value as _iiv, identity_conflict as _ic)
        _found = []
        for _c in IDENTITY_COLUMNS:
            if _c not in data.columns:
                continue
            _raw = list(data[_c])
            if not _raw or any(not _iiv(_v) for _v in _raw):
                return None
            _uniq = {str(_v).strip() for _v in _raw}
            if len(_uniq) != 1:
                return None
            _found.append(next(iter(_uniq)))
        if not _found or _ic(_found):
            return None
        return _found[0]
    except Exception:
        return None


def normalize_strategy_status(value):
    """状态规范化:枚举/已知字符串别名(terminated 等终态同义词)归一;
    未知/bool/数值/None 返回 None,fail-closed 不得绕终态复活守卫。"""
    if isinstance(value, StrategyStatus):
        return value
    _v = getattr(value, 'value', value)
    if isinstance(_v, str):
        return _STATUS_ALIASES.get(_v.strip().lower().replace('-', '_'))
    return None


@dataclass
class StrategySignal:
    """策略信号数据类"""
    timestamp: datetime
    signal_type: SignalType
    price: float
    confidence: float  # 历史字段名:实为未校准规则评分,非概率
    strategy_name: str
    reason: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    position_size: Optional[float] = None
    confidence_calibrated: bool = False  # 全仓无概率校准,恒False除非真校准接入

    def __post_init__(self):
        import math as _m
        if not isinstance(self.timestamp, datetime):
            raise ValueError('StrategySignal.timestamp须datetime')
        _now=datetime.now(self.timestamp.tzinfo) if getattr(self.timestamp,'tzinfo',None) else datetime.now()
        if (self.timestamp-_now).total_seconds()>300:
            raise ValueError('StrategySignal.timestamp未来拒绝')
        if not isinstance(self.signal_type, SignalType):
            raise ValueError('StrategySignal.signal_type须SignalType枚举')
        for _f,_lo in (('price',0),('confidence',None)):
            _v=getattr(self,_f)
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v):
                raise ValueError(f'StrategySignal.{_f}须有限数')
        if self.price <= 0: raise ValueError('StrategySignal.price须>0,零价拒绝(与下游适配器同门)')
        if not (0 <= self.confidence <= 1): raise ValueError('StrategySignal.confidence须[0,1]未校准评分')
        if not isinstance(self.reason, str): raise ValueError('StrategySignal.reason须字符串')
        if not isinstance(self.metadata, dict): raise ValueError('StrategySignal.metadata须dict')
        # iter214:metadata 深拷贝断活引用(外部改 account_id 不得同步
        # 篡改已构造信号)+递归拒绝 NaN/Inf 洗入信号身份/参数。
        from core.strict_json import reject_nonfinite_values as _rnf_ss
        _rnf_ss(self.metadata)
        self.metadata = __import__('copy').deepcopy(self.metadata)
        for _f in ('stop_loss','take_profit'):
            _v=getattr(self,_f)
            if _v is not None and (isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or _v <= 0):
                raise ValueError(f'StrategySignal.{_f}须有限正数')
        # 方向门与下游适配器一致:错边止损/止盈本体即拒,不落库后才爆
        if self.signal_type in (SignalType.BUY, SignalType.STRONG_BUY,
                                SignalType.SELL, SignalType.STRONG_SELL, SignalType.CLOSE_LONG):
            if self.stop_loss is not None and self.stop_loss >= self.price:
                raise ValueError('StrategySignal止损不低于现价方向错误拒绝')
            if self.take_profit is not None and self.take_profit <= self.price:
                raise ValueError('StrategySignal止盈不高于现价方向错误拒绝')
        if self.signal_type == SignalType.CLOSE_SHORT:
            if self.stop_loss is not None and self.stop_loss <= self.price:
                raise ValueError('StrategySignal平空止损不高于现价方向错误拒绝')
            if self.take_profit is not None and self.take_profit >= self.price:
                raise ValueError('StrategySignal平空止盈不低于现价方向错误拒绝')
        _ps=self.position_size
        if _ps is not None and (isinstance(_ps,bool) or not isinstance(_ps,(int,float))
                or not _m.isfinite(_ps) or _ps < 1 or int(_ps) != _ps or _ps > 10**9):
            raise ValueError('StrategySignal.position_size须1..1e9整数股数或None(未定仓位)')
        if not isinstance(self.strategy_name, str) or not self.strategy_name.strip():
            raise ValueError('StrategySignal.strategy_name须非空字符串')
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb_ss
        if not _ivb_ss(self.confidence_calibrated):
            raise ValueError('StrategySignal.confidence_calibrated须合法bool')
        self.confidence_calibrated=_sb(self.confidence_calibrated)
        if self.confidence_calibrated:
            # 全仓无概率校准实现且本类无校准来源字段,True 即编造
            raise ValueError('StrategySignal.confidence_calibrated=True无校准来源拒绝')

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式;dataclass可变,序列化前复验防构造后篡改绕门"""
        self.__post_init__()
        return {
            'timestamp': self.timestamp.isoformat() if isinstance(self.timestamp, datetime) else str(self.timestamp),
            'signal_type': self.signal_type.value if isinstance(self.signal_type, SignalType) else str(self.signal_type),
            'price': float(self.price),
            'confidence': float(self.confidence),
            'score': float(self.confidence),
            'confidence_calibrated': __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.confidence_calibrated),  # 字符串false不冒充已校准
            'strategy_name': str(self.strategy_name),
            'reason': str(self.reason),
            'metadata': __import__('copy').deepcopy(self.metadata),
            'stop_loss': float(self.stop_loss) if self.stop_loss is not None else None,
            'take_profit': float(self.take_profit) if self.take_profit is not None else None,
            'position_size': float(self.position_size) if self.position_size is not None else None
        }

@dataclass
class StrategyParameter:
    """策略参数定义"""
    name: str
    value: Any
    param_type: type
    description: str = ""
    min_value: Optional[Union[int, float]] = None
    max_value: Optional[Union[int, float]] = None
    choices: Optional[List[Any]] = None
    required: bool = True
    default_value: Any = None  # 注册时默认值; value 是当前值, 两者不可混回显

    def __post_init__(self):
        from core.bool_parsing import strict_bool as _sb
        self.required = _sb(self.required, default=True)
        if self.choices is not None and not isinstance(self.choices, (list, tuple, set, frozenset)):
            raise ValueError('choices须list/tuple/set,字符串子串匹配拒绝')

    def validate(self, value: Any) -> bool:
        """验证参数值"""
        try:
            if isinstance(value, bool) and self.param_type is not bool:
                return False
            # 类型检查
            if self.param_type is int:
                if not isinstance(value,int) or isinstance(value,bool):
                    return False
            elif self.param_type is float:
                if not isinstance(value,(int,float)) or isinstance(value,bool):
                    return False
                value = float(value)
            elif not isinstance(value, self.param_type):
                return False

            # 非有限拒绝:NaN与min/max比较恒False旧版穿透可启动
            if isinstance(value, float):
                import math as _m
                if not _m.isfinite(value):
                    return False
            for _b in (self.min_value, self.max_value):
                if _b is not None and (isinstance(_b,bool) or not isinstance(_b,(int,float)) or _b!=_b or abs(_b)==float('inf')):
                    return False
            # 范围检查
            if self.min_value is not None and value < self.min_value:
                return False
            if self.max_value is not None and value > self.max_value:
                return False

            # 选择检查
            if self.choices is not None and value not in self.choices:
                return False

            return True
        except Exception:
            return False


class BaseStrategy(ABC, ModeAwareMixin):
    """策略基类 - 集成事件系统的统一策略接口"""

    def __init__(self, name: str, strategy_type: StrategyType = StrategyType.CUSTOM):
        # 初始化模式感知混入类
        ModeAwareMixin.__init__(self)
        
        """初始化策略

        Args:
            name: 策略名称
            strategy_type: 策略类型
        """
        self.name = name
        self.strategy_type = strategy_type
        self.status = StrategyStatus.INACTIVE
        self.parameters: Dict[str, StrategyParameter] = {}
        self.metadata: Dict[str, Any] = {}
        self.performance_metrics: Dict[str, Any] = {}
        self.created_at = datetime.now()
        self.last_updated = datetime.now()
        self._cache = {}

        # 事件系统相关
        self._event_bus: Optional[EventBus] = None
        self._event_handlers: Dict[str, List[Tuple[str, Callable]]] = {}
        # iter222: 事件未送达须degraded披露(engine读last_degraded)
        self.last_publish_error = None
        self.event_degraded = False
        self.last_degraded = None

        # 初始化默认参数
        self._init_default_parameters()

    def _get_event_bus(self) -> Optional[EventBus]:
        """获取事件总线实例"""
        if self._event_bus is None and EVENT_BUS_AVAILABLE:
            try:
                self._event_bus = get_event_bus()
            except Exception as e:
                logger.debug(f"获取事件总线失败: {e}")
        return self._event_bus

    def publish_event(self, event_type: str, data: Dict[str, Any]) -> bool:
        """发布事件

        Args:
            event_type: 事件类型
            data: 事件数据
        """
        def _undelivered(_err):
            self.last_publish_error = _err
            self.event_degraded = True
            self.last_degraded = f'event_undelivered:{_err}'
            return False
        if not EVENT_BUS_AVAILABLE:
            return _undelivered('event_bus_unavailable')
        bus = self._get_event_bus()
        if bus is None:
            return _undelivered('event_bus_unavailable')
        try:
            _receipt = bus.publish(f"strategy.{event_type}", **data)
            from core.bool_parsing import receipt_delivered as _rd
            if not _rd(_receipt):
                logger.error(
                    f"发布策略事件部分失败: {event_type}: {_receipt}")
                return _undelivered(f"{event_type}: undelivered {_receipt}")
            self.last_publish_error = None
            self.event_degraded = False
            if isinstance(getattr(self, 'last_degraded', None), str) \
                    and self.last_degraded.startswith('event_undelivered:'):
                self.last_degraded = None
            return True
        except Exception as e:
            logger.error(f"发布策略事件失败: {e}")
            return _undelivered(str(e))

    @staticmethod
    def _event_receipt_ok(_r, none_ok=False):
        # 统一 core.bool_parsing.receipt_ok 全标记互核(success/ok/status/
        # error/error_code/degraded/partial/stale/failed 等冲突即失败),
        # 不再本地副本只看 success 漏冲突标记
        from core.bool_parsing import receipt_ok as _rok
        return _rok(_r, none_ok=none_ok) is True

    def subscribe_event(self, event_type: str, handler: Callable) -> str:
        """订阅事件

        Args:
            event_type: 事件类型
            handler: 事件处理函数

        Returns:
            订阅ID
        """
        subscription_id = str(uuid.uuid4())
        bus = self._get_event_bus() if EVENT_BUS_AVAILABLE else None
        if bus is None:
            raise RuntimeError('事件总线不可用,订阅未建立,不冒充订阅成功')
        _existing = self._event_handlers.get(event_type, [])
        if any(_h is handler for _sid, _h in _existing):
            raise RuntimeError('同handler重复订阅拒绝,防事件双发')
        if sum(len(v) for v in self._event_handlers.values()) >= 1000:
            raise RuntimeError('事件订阅超上限拒绝')
        _receipt = bus.subscribe(f"strategy.{event_type}", handler)
        if not self._event_receipt_ok(_receipt, none_ok=True):
            raise RuntimeError(f'订阅回执失败,拒绝假报订阅成功: {_receipt!r}')
        if event_type not in self._event_handlers:
            self._event_handlers[event_type] = []
        self._event_handlers[event_type].append((subscription_id, handler))
        return subscription_id

    def unsubscribe_event(self, subscription_id: str) -> bool:
        """取消订阅事件

        Args:
            subscription_id: 订阅ID

        Returns:
            是否成功取消
        """
        for event_type, handlers in self._event_handlers.items():
            for i, (sub_id, _h) in enumerate(handlers):
                if sub_id == subscription_id:
                    bus = self._get_event_bus() if EVENT_BUS_AVAILABLE else None
                    if bus is None:
                        return False  # 总线不可用不得假报取消成功
                    if bus is not None:
                        try:
                            _receipt = bus.unsubscribe(f"strategy.{event_type}", _h)
                            if not self._event_receipt_ok(_receipt, none_ok=False):
                                return False  # 回执strict失败保留记录可重试
                        except Exception as e:
                            logger.error(f"取消订阅失败: {e}")
                            return False
                    handlers.pop(i)
                    return True
        return False

    def _trigger_signal_generated_event(self, signals: List[StrategySignal]) -> bool:
        """触发信号生成事件;未送达返False+degraded标记"""
        return self.publish_event('signal_generated', {
            'signal_count': len(signals),
            'signals': [s.to_dict() for s in signals]
        })

    def _trigger_strategy_started_event(self) -> bool:
        """触发策略启动事件;未送达返False+degraded标记"""
        return self.publish_event('started', {
            'status': (normalize_strategy_status(getattr(self, 'status', None)).value if normalize_strategy_status(getattr(self, 'status', None)) else 'unknown'),
            'parameters': self.get_parameters_dict()
        })

    def _trigger_strategy_stopped_event(self) -> bool:
        """触发策略停止事件;未送达返False+degraded标记"""
        return self.publish_event('stopped', {
            'status': (normalize_strategy_status(getattr(self, 'status', None)).value if normalize_strategy_status(getattr(self, 'status', None)) else 'unknown'),
            'performance_metrics': self.performance_metrics
        })

    def _trigger_strategy_error_event(self, error: str) -> bool:
        """触发策略错误事件;未送达返False+degraded标记"""
        return self.publish_event('error', {
            'error': error,
            'status': self.status.value
        })

    @abstractmethod
    def _init_default_parameters(self):
        """初始化默认参数 - 子类必须实现"""
        pass

    @abstractmethod
    def generate_signals(self, data: pd.DataFrame) -> List[StrategySignal]:
        """生成交易信号 - 子类必须实现

        Args:
            data: 市场数据DataFrame

        Returns:
            交易信号列表
        """
        pass

    def _generate_signals_with_event(self, data: pd.DataFrame) -> List[StrategySignal]:
        """生成交易信号（带事件触发）"""
        signals = self.generate_signals(data)
        self._trigger_signal_generated_event(signals)
        return signals

    def _normalized_status(self):
        return normalize_strategy_status(getattr(self, 'status', None))

    def _start_with_event(self) -> bool:
        """启动策略（带事件触发）"""
        _status = self._normalized_status()
        if _status is None or _status in _TERMINAL_STATUSES:
            # 字符串终态('stopped'/'terminated')与未知状态一律拒绝复活,
            # 且不覆盖原状态掩盖终态证据
            logger.warning(f"终态/未知状态策略拒绝直接复活启动: {self.name} {self.status!r}")
            return False
        if _status == StrategyStatus.RUNNING:
            logger.warning(f"策略已运行,拒绝重复启动假成功: {self.name}")
            return False
        valid, errors = self.validate_parameters()
        if not valid:
            self._trigger_strategy_error_event(f"参数验证失败: {errors}")
            return False

        self.status = StrategyStatus.RUNNING
        self._trigger_strategy_started_event()
        return True

    def _stop_with_event(self) -> bool:
        """停止策略（带事件触发）"""
        _status = self._normalized_status()
        if _status is None or _status in _TERMINAL_STATUSES:
            logger.warning(f"终态/未知状态策略拒绝stop覆盖: {self.name} {self.status!r}")
            return False
        self.status = StrategyStatus.STOPPED
        self._trigger_strategy_stopped_event()
        return True

    def add_parameter(self, name: str, value: Any, param_type: type,
                      description: str = "", min_value=None, max_value=None,
                      choices=None, required=True, replace=False):
        """添加策略参数(iter214:重名默认拒绝,显式 replace=True 才覆写;
        封顶 1024;name strip 非空;值/界/choices/required 全验,
        非法不落半状态。存量调用方均唯一名合法值,无依赖静默覆写。)"""
        import math as _math_ap
        from core.bool_parsing import strict_bool as _sb_ap, \
            is_valid_bool_value as _ivb_ap
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"参数名须非空字符串: {name!r}")
        _name = name.strip()
        if len(_name) > 128:
            raise ValueError("参数名超长拒绝")
        if not isinstance(param_type, type):
            raise ValueError(f"param_type须为type: {param_type!r}")
        if not isinstance(description, str):
            raise ValueError("description须为字符串")
        if not _ivb_ap(required):
            raise ValueError(f"required须合法bool: {required!r}")
        _required = _sb_ap(required)
        if not _ivb_ap(replace):
            raise ValueError(f"replace须合法bool: {replace!r}")
        _replace = _sb_ap(replace)
        if _name in self.parameters and not _replace:
            raise ValueError(
                f"参数{_name}已存在拒绝静默覆写(显式replace=True)")
        if _name not in self.parameters and len(self.parameters) >= 1024:
            raise ValueError("策略参数数超上限1024拒绝")
        for _bname, _b in (('min_value', min_value), ('max_value', max_value)):
            if _b is not None and (isinstance(_b, bool) or not isinstance(
                    _b, (int, float)) or not _math_ap.isfinite(float(_b))):
                raise ValueError(f"{_bname}须有限数值或None: {_b!r}")
        if min_value is not None and max_value is not None \
                and min_value > max_value:
            raise ValueError("min_value>max_value拒绝")
        _choices = None
        if choices is not None:
            if isinstance(choices, (str, bytes)) or not isinstance(
                    choices, (list, tuple, set, frozenset)):
                raise ValueError("choices须list/tuple/set,字符串子串匹配拒绝")
            _choices = __import__('copy').deepcopy(list(choices))
            if not _choices:
                raise ValueError("choices不得为空(无合法值)")
            from core.strict_json import reject_nonfinite_values as _rnf_ap
            _rnf_ap(_choices)
        if value is None:
            if _required:
                raise ValueError(f"required参数{_name}值不得为None")
        else:
            from core.strict_json import reject_nonfinite_values as _rnf_ap2
            _rnf_ap2(value)
        _param = StrategyParameter(
            name=_name,
            value=__import__('copy').deepcopy(value),
            param_type=param_type,
            description=description,
            min_value=min_value,
            max_value=max_value,
            choices=_choices,
            required=_required,
            default_value=__import__('copy').deepcopy(value)
        )
        if value is not None and not _param.validate(value):
            raise ValueError(
                f"参数{_name}值非法拒绝: {value!r}(类型/范围/choices)")
        if _choices is not None and any(
                not _param.validate(_c) for _c in _choices):
            raise ValueError(f"参数{_name} choices含非法值拒绝: {_choices!r}")
        self.parameters[_name] = _param

    def set_parameter(self, name: str, value: Any) -> bool:
        """设置参数值"""
        if name not in self.parameters:
            return False

        param = self.parameters[name]
        if param.validate(value):
            _old=param.value
            param.value = float(value) if param.param_type is float else __import__('copy').deepcopy(value)
            _ok,_errs=self.validate_parameters()
            if not _ok:
                param.value=_old; return False
            self.last_updated = datetime.now()
            self._clear_cache()
            return True
        return False

    def get_parameter(self, name: str, default=None) -> Any:
        """获取参数值"""
        if name in self.parameters:
            return __import__('copy').deepcopy(self.parameters[name].value)
        return __import__('copy').deepcopy(default)

    def get_parameters_dict(self) -> Dict[str, Any]:
        """获取所有参数的字典"""
        return {name: __import__('copy').deepcopy(param.value) for name, param in self.parameters.items()}

    def validate_parameters(self) -> Tuple[bool, List[str]]:
        """验证所有参数"""
        errors = []
        for name, param in self.parameters.items():
            if param.required and param.value is None:
                errors.append(f"Required parameter '{name}' is missing")
            elif param.value is not None and not param.validate(param.value):
                errors.append(
                    f"Parameter '{name}' has invalid value: {param.value}")

        for _a,_b in (('short_period','long_period'),('fast_period','slow_period')):
            if _a in self.parameters and _b in self.parameters:
                _va,_vb=self.parameters[_a].value,self.parameters[_b].value
                if isinstance(_va,(int,float)) and isinstance(_vb,(int,float)) and not _va<_vb:
                    errors.append(f"Parameter '{_a}' must be < '{_b}'")
        return len(errors) == 0, errors

    def calculate_confidence(self, data: pd.DataFrame, signal_index: int) -> float:
        """未校准规则评分 - 可被子类重写(非概率)"""
        return 0.0  # 未实现评分不得编造中等置信，子类应重写

    def preprocess_data(self, data: pd.DataFrame) -> pd.DataFrame:
        """数据预处理 - 可被子类重写"""
        return data.copy()

    def postprocess_signals(self, signals: List[StrategySignal]) -> List[StrategySignal]:
        """信号后处理 - 可被子类重写"""
        return signals

    def get_required_columns(self) -> List[str]:
        """获取策略所需的数据列 - 可被子类重写"""
        return ['open', 'high', 'low', 'close', 'volume']

    @staticmethod
    def _signal_metadata(data: pd.DataFrame) -> Dict[str, Any]:
        """信号身份元数据:写入数据身份(symbol+stock_code同值),
        下游/引擎可互核标的;无身份返空dict(validate_data已拒绝)。"""
        _ident = data_identity_value(data)
        if _ident is None:
            return {}
        return {'symbol': _ident, 'stock_code': _ident}

    def validate_data(self, data: pd.DataFrame) -> Tuple[bool, List[str]]:
        """验证输入数据"""
        errors = []
        if data is None or not hasattr(data,'columns'):
            return False, ["Data is None or not a DataFrame"]
        required_columns = self.get_required_columns()
        if data.columns.has_duplicates:
            return False, ["Duplicate column names"]
        # attrs 降级/未评估计 errors(迭代212):降级数据不得报
        # validate 通过冒充干净数据
        try:
            from core.cache_freshness import attrs_degraded_reason
            _attrs_reason = attrs_degraded_reason(
                getattr(data, 'attrs', None))
        except Exception:
            _attrs_reason = 'attrs_unverifiable'
        if _attrs_reason:
            errors.append(f"Data attrs degraded: {_attrs_reason}")

        for col in required_columns:
            if col not in data.columns:
                errors.append(f"Required column '{col}' is missing")

        if len(data) == 0:
            errors.append("Data is empty")
        else:
            import numpy as _np
            for col in required_columns:
                if col in data.columns:
                    if col in ('open','high','low','close','volume') and (str(data[col].dtype)=='bool' or any(isinstance(_x,bool) for _x in data[col].tolist())):
                        errors.append(f"Column '{col}' has bool values"); continue
                    _v = _np.asarray(data[col], dtype=float) if col in ('open','high','low','close','volume') else None
                    if _v is not None:
                        if not _np.all(_np.isfinite(_v)):
                            errors.append(f"Column '{col}' has non-finite values")
                        elif col != 'volume' and _np.any(_v <= 0):
                            errors.append(f"Column '{col}' has non-positive prices")
                        elif col == 'volume' and _np.any(_v < 0):
                            errors.append("Column 'volume' has negative values")
            if all(c in data.columns for c in ('open','high','low','close')):
                try:
                    _o,_h,_l,_c=(data[c].astype(float) for c in ('open','high','low','close'))
                    if ((_h<_l)|(_h<_o)|(_h<_c)|(_l>_o)|(_l>_c)).any():
                        errors.append("OHLC inconsistency (high/low vs open/close)")
                except Exception as _e:
                    errors.append(f"OHLC check failed: {_e}")
            _id_seen=set()
            _id_present=[_c for _c in IDENTITY_COLUMNS if _c in data.columns]
            if not _id_present:
                # iter216:无身份列单标的数据标的不可核,validate不得
                # 通过冒充已知标的(信号将无身份入缓存/下单串号)
                errors.append(
                    "Identity column missing: one of "
                    "code/symbol/stock_code/ts_code required "
                    "(single-symbol identity unverifiable)")
            for _idc in ('code','symbol','stock_code','ts_code'):
                if _idc in data.columns:
                    _raw=data[_idc]
                    from core.symbol_identity import is_valid_identity_value as _iiv_bs
                    if any(not _iiv_bs(_v) for _v in _raw.tolist()):
                        errors.append(f"Identity column '{_idc}' has invalid identity (non-string identity bool/numeric/placeholder rejected)")
                        continue
                    _ids=_raw.astype(str).str.strip()
                    _bad=_raw.isna()|(_ids=='')|(_ids.str.lower().isin(('nan','none','<na>')))
                    _ids=_ids[~_bad]
                    if _bad.any() or len(_ids)==0 or _ids.nunique()!=1:
                        errors.append(f"Identity column '{_idc}' missing or multi-symbol panel")
                    else:
                        _id_seen.add(_ids.iloc[0].upper())
            if len(_id_seen)>1:
                # 裸码与带市场后缀可匹配(600000 vs 600000.SH合法),双边带市场不一致才冲突
                from core.symbol_identity import identity_conflict as _ic
                if _ic(sorted(_id_seen)):
                    errors.append(f"Identity columns conflict: {sorted(_id_seen)}")
            if data.index.has_duplicates:
                errors.append("Index has duplicates")
            if not data.index.is_monotonic_increasing:
                errors.append("Index is not monotonic increasing (乱序时间产生未来函数)")
            import pandas as _pd2
            if _pd2.api.types.is_integer_dtype(data.index) and not isinstance(data.index,_pd2.DatetimeIndex):
                errors.append("Integer index is not a datetime index")
            try:
                import pandas as _pd
                _idx = _pd.to_datetime(data.index, errors='coerce', format='mixed')
                _valid = _idx[_idx.notna()]
                if len(_valid):
                    _tz = getattr(_valid, 'tz', None)
                    _now_idx = _pd.Timestamp.now(tz=_tz) if _tz is not None else _pd.Timestamp.now()
                    if (_valid > _now_idx).any():
                        errors.append("Index has future timestamps")
                if _idx.isna().any():
                    errors.append(
                        f"Index has {int(_idx.isna().sum())} unparseable timestamps")
            except Exception as _e:
                errors.append(f"Index timestamp check failed: {_e}")
            # 多时间轴互核:索引与 date/datetime/timestamp 等列逐行相等,
            # 陈旧列不得被新鲜索引掩盖(反之亦然)
            try:
                import pandas as _pd3
                _axes = {}
                if isinstance(data.index, _pd3.DatetimeIndex):
                    _axes['index'] = _pd3.Series(data.index)
                for _dc in ('date', 'datetime', 'timestamp', 'trade_date',
                            'time'):
                    if _dc in data.columns:
                        _col = data[_dc]
                        # 纯时分秒 time 列(HH:MM[:SS])只核时分秒与
                        # 索引一致,不按日期轴误杀日内数据(迭代212)
                        if _dc == 'time' and len(_col) and all(
                                isinstance(_v, str)
                                and len(_v.strip()) <= 8
                                and ':' in _v for _v in _col):
                            _parsed_t = _pd3.to_datetime(
                                _col, errors='coerce')
                            if _parsed_t.isna().any():
                                errors.append(
                                    "Time axis 'time' has unparseable "
                                    "timestamps")
                            elif isinstance(data.index,
                                            _pd3.DatetimeIndex) and (
                                    [ _t.time() for _t in _parsed_t]
                                    != [_t.time() for _t in data.index]):
                                # 索引为午夜日期轴时时分秒无可比基准,
                                # 仅日内索引才逐行核时分秒
                                if not bool((data.index
                                             == data.index.normalize()
                                             ).all()):
                                    errors.append(
                                        "Time axes conflict: 'time' vs "
                                        "'index'时分秒不一致")
                            continue
                        if _pd3.api.types.is_numeric_dtype(_col) and not _pd3.api.types.is_bool_dtype(_col):
                            _axes[_dc] = _pd3.to_datetime(_col.astype(str), format='%Y%m%d', errors='coerce')
                        else:
                            _axes[_dc] = _pd3.to_datetime(_col, errors='coerce')
                _items = list(_axes.items())
                for _an, _ax in _items:
                    if _ax.isna().any():
                        errors.append(f"Time axis '{_an}' has unparseable timestamps")
                    elif _ax.duplicated().any() or not _ax.is_monotonic_increasing:
                        errors.append(f"Time axis '{_an}' duplicated or not monotonic increasing")
                    else:
                        _mx = _pd3.Timestamp(_ax.max())
                        _now = _pd3.Timestamp.now(tz=_mx.tzinfo) if _mx.tzinfo is not None else _pd3.Timestamp.now()
                        if _mx > _now:
                            errors.append(f"Time axis '{_an}' has future timestamps")
                if len(_items) > 1:
                    _rn, _ref = _items[0]
                    def _norm3(_a, _b):
                        # 时区统一:双aware转UTC;单aware时naive按aware时区墙钟解释
                        if _a.tz is not None and _b.tz is not None:
                            return (_a.tz_convert('UTC').tz_localize(None),
                                    _b.tz_convert('UTC').tz_localize(None))
                        if _a.tz is not None:
                            return (_a.tz_convert('UTC').tz_localize(None),
                                    _b.tz_localize(_a.tz).tz_convert('UTC').tz_localize(None))
                        if _b.tz is not None:
                            return (_a.tz_localize(_b.tz).tz_convert('UTC').tz_localize(None),
                                    _b.tz_convert('UTC').tz_localize(None))
                        return _a, _b
                    for _an, _ax in _items[1:]:
                        if _ref.isna().any() or _ax.isna().any():
                            continue
                        _a, _b = _pd3.DatetimeIndex(_ref), _pd3.DatetimeIndex(_ax)
                        if len(_a) != len(_b):
                            errors.append(f"Time axes conflict: '{_an}' vs '{_rn}'逐行不一致")
                            continue
                        # date-only同日规则:任一轴全午夜只比日期(各自本地日),
                        # date午夜 vs index15:00同日合法不冲突
                        _a_day = _a.normalize(); _b_day = _b.normalize()
                        if bool((_a == _a_day).all()) or bool((_b == _b_day).all()):
                            _ad = _a_day.tz_localize(None) if _a_day.tz is not None else _a_day
                            _bd = _b_day.tz_localize(None) if _b_day.tz is not None else _b_day
                            if not (_ad.values == _bd.values).all():
                                errors.append(f"Time axes conflict: '{_an}' vs '{_rn}'日期不一致")
                            continue
                        _na, _nb = _norm3(_a, _b)
                        if not (_na.values == _nb.values).all():
                            errors.append(f"Time axes conflict: '{_an}' vs '{_rn}'逐行不一致")
            except Exception as _e:
                errors.append(f"Time axes cross-check failed: {_e}")
        return len(errors) == 0, errors

    def get_strategy_info(self):
        """获取策略信息"""
        from core.strategy_extensions import StrategyInfo, ParameterDef, StrategyType as ExtStrategyType

        # 将 BaseStrategy 的参数转换为 ParameterDef 列表
        parameter_defs = []
        for name, param in self.parameters.items():
            parameter_defs.append(ParameterDef(
                name=name,
                type=param.param_type,
                default_value=__import__('copy').deepcopy(param.default_value if param.default_value is not None else param.value),
                description=param.description,
                min_value=param.min_value,
                max_value=param.max_value,
                choices=__import__('copy').deepcopy(param.choices),
                required=param.required
            ))

        # 映射策略类型
        strategy_type_map = {
            StrategyType.TREND_FOLLOWING: ExtStrategyType.TREND_FOLLOWING,
            StrategyType.MEAN_REVERSION: ExtStrategyType.MEAN_REVERSION,
            StrategyType.MOMENTUM: ExtStrategyType.MOMENTUM,
            StrategyType.ARBITRAGE: ExtStrategyType.ARBITRAGE,
            StrategyType.TECHNICAL: ExtStrategyType.TECHNICAL,
            StrategyType.FUNDAMENTAL: ExtStrategyType.FUNDAMENTAL,
            StrategyType.QUANTITATIVE: ExtStrategyType.QUANTITATIVE,
            StrategyType.MACHINE_LEARNING: ExtStrategyType.MACHINE_LEARNING,
            StrategyType.CUSTOM: ExtStrategyType.CUSTOM,
        }

        ext_strategy_type = strategy_type_map.get(self.strategy_type, ExtStrategyType.CUSTOM)

        # 创建 StrategyInfo 对象
        strategy_info = StrategyInfo(
            name=self.name,
            display_name=self.name,
            description=self.metadata.get('description', ''),
            version=self.metadata.get('version', '1.0.0'),
            author=self.metadata.get('author', 'Unknown'),
            strategy_type=ext_strategy_type,
            parameters=parameter_defs,
            supported_assets=[],
            time_frames=[],
            tags=__import__('copy').deepcopy(self.metadata.get('tags', [])),
            created_at=self.created_at,
            updated_at=self.last_updated
        )

        return strategy_info

    def save_config(self, filepath: Union[str, Path]) -> bool:
        """保存策略配置"""
        try:
            config = {
                'name': self.name,
                'type': self.strategy_type.value,
                'parameters': {
                    name: {
                        'value': __import__('copy').deepcopy(param.value),
                        'type': param.param_type.__name__,
                        'description': param.description,
                        'min_value': param.min_value,
                        'max_value': param.max_value,
                        'choices': __import__('copy').deepcopy(param.choices),
                        'required': param.required
                    }
                    for name, param in self.parameters.items()
                },
                # iter213:身份键不落盘,防load侧自产自拒/洗身份
                'metadata': {k: __import__('copy').deepcopy(v)
                             for k, v in self.metadata.items()
                             if k not in ('name', 'database_id', 'persisted')},
                'created_at': self.created_at.isoformat(),
                'last_updated': self.last_updated.isoformat()
            }

            _text = json.dumps(config, indent=2, ensure_ascii=False, allow_nan=False)
            # iter216:固定 .tmp 名跟随预置 symlink 可覆盖任意文件;
            # 同目录 mkstemp 随机名 O_EXCL 创建(不跟随 symlink),
            # 写完 os.replace 原子替换(目标 symlink 本身被替换,
            # 不写穿到其指向文件);失败清理自建临时文件。
            import os as _os, tempfile as _tf
            _dest = Path(filepath)
            if not str(_dest).strip():
                return False
            _fd, _tmp = _tf.mkstemp(
                dir=str(_dest.parent) if str(_dest.parent) else '.',
                prefix=_dest.name + '.', suffix='.tmp')
            try:
                with _os.fdopen(_fd, 'w', encoding='utf-8') as f:
                    f.write(_text)
                    f.flush()
                    _os.fsync(f.fileno())
                _os.replace(_tmp, _dest)
            except Exception:
                try:
                    _os.unlink(_tmp)
                except OSError:
                    pass
                raise
            return True
        except Exception as e:
            logger.info(f"Failed to save strategy config: {e}")
            return False

    def load_config(self, filepath: Union[str, Path]) -> bool:
        """加载策略配置"""
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                # 严格解析:重复键取后值会洗策略身份/参数,NaN/
                # Infinity 洗进参数一律拒绝(迭代212)
                from core.strict_json import strict_json_loads
                config = strict_json_loads(f.read())

            if not isinstance(config, dict):
                return False
            _unk_top=set(config)-{'name','type','parameters','metadata','created_at','last_updated','version','description'}
            if _unk_top:
                logger.warning(f"load_config未知顶层键拒绝假应用: {sorted(_unk_top)}"); return False
            if config.get('name') not in (None, self.name) or config.get('type') not in (None, self.strategy_type.value):
                logger.warning(f"load_config策略身份不匹配拒绝: {config.get('name')}/{config.get('type')}")
                return False
            if not isinstance(config.get('metadata', {}), dict):
                return False
            # iter213:metadata身份键互核/剔除——name冲突拒绝,
            # database_id/persisted与现行冲突拒绝,无现行时剔除不
            # 采信文件身份(旧存档含身份键仍可加载其余metadata)
            _meta_in = config.get('metadata', {})
            if _meta_in.get('name') is not None and _meta_in.get('name') != self.name:
                logger.warning(
                    f"load_config metadata身份不匹配拒绝: {_meta_in.get('name')}")
                return False
            for _ik in ('database_id', 'persisted'):
                if _ik in _meta_in and _ik in self.metadata and \
                        str(_meta_in.get(_ik)) != str(self.metadata.get(_ik)):
                    logger.warning(
                        f"load_config metadata身份键冲突拒绝: {_ik}")
                    return False
            # 加载参数:逐项校验原子应用,未知/非法不静默跳过报成功
            if 'parameters' not in config or not isinstance(config.get('parameters'), dict):
                logger.warning("load_config缺parameters段拒绝假成功"); return False
            from core.bool_parsing import strict_bool as _sb_lc, \
                is_valid_bool_value as _ivb_lc
            def _cur_required(_p):
                _rv = getattr(_p, 'required', True)
                return _sb_lc(_rv) if _ivb_lc(_rv) else True
            _required={n for n,p in self.parameters.items() if _cur_required(p)}
            if not _required.issubset(set(config['parameters'])):
                logger.warning(f"load_config缺required参数: {_required-set(config['parameters'])}"); return False
            _pending = {}
            for name, param_config in config.get('parameters', {}).items():
                if name not in self.parameters:
                    logger.warning(f"load_config未知参数拒绝: {name}")
                    return False
                if isinstance(param_config, dict):
                    _unk_p=set(param_config)-{'value','min_value','max_value','choices','required','description','type','name'}
                    if _unk_p:
                        logger.warning(f"load_config参数{name}未知字段拒绝: {sorted(_unk_p)}"); return False
                    for _rk in ('min_value','max_value'):
                        if _rk in param_config and param_config[_rk] != getattr(self.parameters[name],_rk,None):
                            logger.warning(f"load_config参数{name}.{_rk}与现行范围不一致拒绝假应用"); return False
                    # iter214:choices/required/type/name 与现行定义互核,
                    # 不一致整批拒绝——此前静默忽略假应用(文件宣称放宽
                    # choices/改 required/改类型却报加载成功)。
                    _cur = self.parameters[name]
                    if 'name' in param_config and param_config['name'] != name:
                        logger.warning(f"load_config参数{name}.name不一致拒绝"); return False
                    if 'type' in param_config and param_config['type'] != _cur.param_type.__name__:
                        logger.warning(f"load_config参数{name}.type与现行不一致拒绝假应用: {param_config['type']!r} vs {_cur.param_type.__name__}"); return False
                    if 'required' in param_config and (
                            not _ivb_lc(param_config['required'])
                            or _sb_lc(param_config['required']) != _cur_required(_cur)):
                        logger.warning(f"load_config参数{name}.required与现行不一致拒绝假应用"); return False
                    if 'choices' in param_config:
                        _file_choices = param_config['choices']
                        _cur_choices = (list(_cur.choices)
                                        if isinstance(_cur.choices, (list, tuple, set, frozenset))
                                        else _cur.choices)
                        if _file_choices != _cur_choices:
                            logger.warning(f"load_config参数{name}.choices与现行不一致拒绝假应用"); return False
                _v = param_config.get('value') if isinstance(param_config, dict) else None
                if _v is None and not _cur_required(self.parameters[name]):
                    pass  # 可选参数 None 存档往返合法
                elif not self.parameters[name].validate(_v):
                    logger.warning(f"load_config参数非法拒绝: {name}={_v!r}")
                    return False
                _pending[name] = __import__('copy').deepcopy(_v)
            _old={n:self.parameters[n].value for n in _pending}
            for name, _v in _pending.items():
                self.parameters[name].value = _v
            _ok,_errs=self.validate_parameters()
            if not _ok:
                for _n,_v in _old.items(): self.parameters[_n].value=_v
                logger.warning(f"load_config跨参数校验失败原子拒绝: {_errs}")
                return False

            # 加载元数据(身份键已互核,合并前剔除不覆盖现行身份)
            self.metadata.update({
                k: v for k, v in config.get('metadata', {}).items()
                if k not in ('name', 'database_id', 'persisted')})

            self.last_updated = datetime.now()
            self._clear_cache()

            return True
        except Exception as e:
            logger.info(f"Failed to load strategy config: {e}")
            return False

    @staticmethod
    def _hash_typed(hasher, value, _depth=0, _seen=None):
        """带类型指纹流式哈希:1/'1'/True/1.0 不得同键。

        容器逐元素喂哈希不物化全量字符串;深度/循环有界。
        """
        def _upd(text):
            hasher.update(text.encode('utf-8', 'surrogatepass'))
            hasher.update(b'\x00')
        if _seen is None:
            _seen = set()
        if value is None or isinstance(value, bool):
            _upd(f"{type(value).__name__}:{value!r}")
        elif isinstance(value, int):
            _upd(f"int:{value}")
        elif isinstance(value, float):
            _upd(f"float:{value!r}")
        elif isinstance(value, str):
            _upd(f"str:{len(value)}:{value}")
        elif isinstance(value, (bytes, bytearray)):
            _upd(f"{type(value).__name__}:{len(value)}")
            hasher.update(bytes(value))
        elif isinstance(value, Enum):
            _upd(f"enum:{type(value).__module__}.{type(value).__qualname__}")
            BaseStrategy._hash_typed(hasher, value.value, _depth + 1, _seen)
        elif isinstance(value, datetime):
            _upd(f"datetime:{value.isoformat()}:{value.tzinfo!r}")
        elif _depth >= 8:
            _upd(f"deep:{type(value).__module__}.{type(value).__qualname__}:"
                 f"{repr(value)[:512]}")
        elif isinstance(value, dict):
            if id(value) in _seen:
                _upd('dict:cycle'); return
            _seen.add(id(value))
            try:
                _upd(f"dict:{len(value)}")
                def _key_fp(item):
                    _kh = hashlib.md5(usedforsecurity=False)
                    BaseStrategy._hash_typed(_kh, item[0], _depth + 1, set())
                    return _kh.digest()
                for _k, _v in sorted(value.items(), key=_key_fp):
                    BaseStrategy._hash_typed(hasher, _k, _depth + 1, _seen)
                    BaseStrategy._hash_typed(hasher, _v, _depth + 1, _seen)
            finally:
                _seen.discard(id(value))
        elif isinstance(value, (list, tuple)):
            if id(value) in _seen:
                _upd('seq:cycle'); return
            _seen.add(id(value))
            try:
                _upd(f"{type(value).__name__}:{len(value)}")
                for _item in value:
                    BaseStrategy._hash_typed(hasher, _item, _depth + 1, _seen)
            finally:
                _seen.discard(id(value))
        elif isinstance(value, (set, frozenset)):
            _upd(f"{type(value).__name__}:{len(value)}")
            _fps = []
            for _item in value:
                _ih = hashlib.md5(usedforsecurity=False)
                BaseStrategy._hash_typed(_ih, _item, _depth + 1, set())
                _fps.append(_ih.digest())
            for _fp in sorted(_fps):
                hasher.update(_fp)
        elif isinstance(value, np.ndarray):
            _upd(f"ndarray:{value.dtype}:{value.shape}")
            if value.dtype == object:
                for _item in value.flat:
                    BaseStrategy._hash_typed(hasher, _item, _depth + 1, _seen)
            else:
                _view = memoryview(np.ascontiguousarray(value)).cast('B')
                for _i in range(0, len(_view), 1 << 20):
                    hasher.update(_view[_i:_i + (1 << 20)])
        elif isinstance(value, (pd.DataFrame, pd.Series)):
            _upd(f"{type(value).__name__}:{value.shape}:"
                 f"{[str(d) for d in getattr(value, 'dtypes', [value.dtype])]}")
            _hv = pd.util.hash_pandas_object(value, index=True).values
            _view = memoryview(np.ascontiguousarray(_hv)).cast('B')
            for _i in range(0, len(_view), 1 << 20):
                hasher.update(_view[_i:_i + (1 << 20)])
        elif isinstance(value, np.generic):
            _upd(f"np:{type(value).__name__}:{value!r}")
        elif hasattr(value, '__dict__'):
            if id(value) in _seen:
                _upd('obj:cycle'); return
            _seen.add(id(value))
            try:
                _upd(f"obj:{type(value).__module__}.{type(value).__qualname__}")
                BaseStrategy._hash_typed(
                    hasher,
                    {k: v for k, v in vars(value).items()
                     if not callable(v)},
                    _depth + 1, _seen)
            finally:
                _seen.discard(id(value))
        else:
            _upd(f"{type(value).__module__}.{type(value).__qualname__}:"
                 f"{repr(value)[:512]}")

    def get_cache_key(self, data: pd.DataFrame) -> str:
        """生成缓存键:类型敏感指纹,索引流式哈希不物化全索引。"""
        _dh = hashlib.md5(usedforsecurity=False)
        self._hash_typed(_dh, list(data.columns))
        self._hash_typed(_dh, [str(d) for d in data.dtypes])
        self._hash_typed(_dh, data.shape)
        self._hash_typed(_dh, str(data.index.dtype))
        self._hash_typed(_dh, list(data.index.names))
        self._hash_typed(_dh, getattr(data, 'attrs', {}) or {})
        # hash_pandas_object(index=True) 已含索引值(类型敏感),
        # 分块喂哈希,不再 list(index.astype(str)) 物化全索引
        _hv = pd.util.hash_pandas_object(data, index=True).values
        _view = memoryview(np.ascontiguousarray(_hv)).cast('B')
        for _i in range(0, len(_view), 1 << 20):
            _dh.update(_view[_i:_i + (1 << 20)])
        data_hash = _dh.hexdigest()[:16]
        _ph = hashlib.md5(usedforsecurity=False)
        self._hash_typed(_ph, self.get_parameters_dict())
        self._hash_typed(_ph, self.metadata or {})
        self._hash_typed(_ph, {k: v for k, v in vars(self).items()
                               if k != '_cache' and not callable(v)})
        params_hash = _ph.hexdigest()
        return f"{type(self).__module__}.{type(self).__qualname__}:{self.name}_{data_hash}_{params_hash}"

    def _clear_cache(self):
        """清空缓存"""
        self._cache.clear()

    def __str__(self) -> str:
        _st = normalize_strategy_status(getattr(self, 'status', None))
        return f"{self.__class__.__name__}(name='{self.name}', type='{getattr(self.strategy_type, 'value', self.strategy_type)}', status='{_st.value if _st else 'unknown'}')"

    def __repr__(self) -> str:
        return self.__str__()
