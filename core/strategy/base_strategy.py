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

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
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
        if not EVENT_BUS_AVAILABLE:
            self.last_publish_error = 'event_bus_unavailable'
            return False
        bus = self._get_event_bus()
        if bus is None:
            self.last_publish_error = 'event_bus_unavailable'
            return False
        try:
            _receipt = bus.publish(f"strategy.{event_type}", **data)
            if _receipt is False or (isinstance(_receipt, dict) and (_receipt.get('errors') or _receipt.get('published') is False)):
                self.last_publish_error = f"{event_type}: {_receipt['errors']} handler(s) failed"
                logger.error(f"发布策略事件部分失败: {self.last_publish_error}")
                return False
            self.last_publish_error = None
            return True
        except Exception as e:
            self.last_publish_error = str(e)
            logger.error(f"发布策略事件失败: {e}")
            return False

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
        bus.subscribe(f"strategy.{event_type}", handler)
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
                            bus.unsubscribe(f"strategy.{event_type}", _h)
                        except Exception as e:
                            logger.error(f"取消订阅失败: {e}")
                            return False
                    handlers.pop(i)
                    return True
        return False

    def _trigger_signal_generated_event(self, signals: List[StrategySignal]) -> None:
        """触发信号生成事件"""
        self.publish_event('signal_generated', {
            'signal_count': len(signals),
            'signals': [s.to_dict() for s in signals]
        })

    def _trigger_strategy_started_event(self) -> None:
        """触发策略启动事件"""
        self.publish_event('started', {
            'status': self.status.value,
            'parameters': self.get_parameters_dict()
        })

    def _trigger_strategy_stopped_event(self) -> None:
        """触发策略停止事件"""
        self.publish_event('stopped', {
            'status': self.status.value,
            'performance_metrics': self.performance_metrics
        })

    def _trigger_strategy_error_event(self, error: str) -> None:
        """触发策略错误事件"""
        self.publish_event('error', {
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

    def _start_with_event(self) -> bool:
        """启动策略（带事件触发）"""
        if self.status in (StrategyStatus.STOPPED, StrategyStatus.COMPLETED, StrategyStatus.ERROR):
            logger.warning(f"终态策略拒绝直接复活启动: {self.name} {self.status}")
            return False
        if self.status == StrategyStatus.RUNNING:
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
        if self.status in (StrategyStatus.COMPLETED, StrategyStatus.ERROR, StrategyStatus.STOPPED):
            logger.warning(f"终态策略拒绝stop覆盖: {self.name} {self.status}")
            return False
        self.status = StrategyStatus.STOPPED
        self._trigger_strategy_stopped_event()
        return True

    def add_parameter(self, name: str, value: Any, param_type: type,
                      description: str = "", min_value=None, max_value=None,
                      choices=None, required=True):
        """添加策略参数"""
        self.parameters[name] = StrategyParameter(
            name=name,
            value=__import__('copy').deepcopy(value),
            param_type=param_type,
            description=description,
            min_value=min_value,
            max_value=max_value,
            choices=__import__('copy').deepcopy(choices),
            required=required,
            default_value=__import__('copy').deepcopy(value)
        )

    def set_parameter(self, name: str, value: Any) -> bool:
        """设置参数值"""
        if name not in self.parameters:
            return False

        param = self.parameters[name]
        if param.validate(value):
            param.value = float(value) if param.param_type is float else __import__('copy').deepcopy(value)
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

    def validate_data(self, data: pd.DataFrame) -> Tuple[bool, List[str]]:
        """验证输入数据"""
        errors = []
        required_columns = self.get_required_columns()

        for col in required_columns:
            if col not in data.columns:
                errors.append(f"Required column '{col}' is missing")

        if len(data) == 0:
            errors.append("Data is empty")
        else:
            import numpy as _np
            for col in required_columns:
                if col in data.columns:
                    _v = _np.asarray(data[col], dtype=float) if col in ('open','high','low','close','volume') else None
                    if _v is not None:
                        if not _np.all(_np.isfinite(_v)):
                            errors.append(f"Column '{col}' has non-finite values")
                        elif col != 'volume' and _np.any(_v <= 0):
                            errors.append(f"Column '{col}' has non-positive prices")
                        elif col == 'volume' and _np.any(_v < 0):
                            errors.append("Column 'volume' has negative values")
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
                if len(_valid) and (_valid > _pd.Timestamp.now()).any():
                    errors.append("Index has future timestamps")
                if _idx.isna().any() and len(_valid):
                    errors.append(
                        f"Index has {int(_idx.isna().sum())} unparseable timestamps")
            except Exception as _e:
                errors.append(f"Index timestamp check failed: {_e}")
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
                'metadata': __import__('copy').deepcopy(self.metadata),
                'created_at': self.created_at.isoformat(),
                'last_updated': self.last_updated.isoformat()
            }

            _text = json.dumps(config, indent=2, ensure_ascii=False, allow_nan=False)
            _tmp = str(filepath) + '.tmp'
            with open(_tmp, 'w', encoding='utf-8') as f:
                f.write(_text)
            import os as _os; _os.replace(_tmp, filepath)
            return True
        except Exception as e:
            logger.info(f"Failed to save strategy config: {e}")
            return False

    def load_config(self, filepath: Union[str, Path]) -> bool:
        """加载策略配置"""
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                config = json.load(f)

            if config.get('name') not in (None, self.name) or config.get('type') not in (None, self.strategy_type.value):
                logger.warning(f"load_config策略身份不匹配拒绝: {config.get('name')}/{config.get('type')}")
                return False
            if not isinstance(config.get('metadata', {}), dict):
                return False
            # 加载参数:逐项校验原子应用,未知/非法不静默跳过报成功
            if 'parameters' not in config or not isinstance(config.get('parameters'), dict):
                logger.warning("load_config缺parameters段拒绝假成功"); return False
            _required={n for n,p in self.parameters.items() if getattr(p,'required',False)}
            if not _required.issubset(set(config['parameters'])):
                logger.warning(f"load_config缺required参数: {_required-set(config['parameters'])}"); return False
            _pending = {}
            for name, param_config in config.get('parameters', {}).items():
                if name not in self.parameters:
                    logger.warning(f"load_config未知参数拒绝: {name}")
                    return False
                _v = param_config.get('value') if isinstance(param_config, dict) else None
                if not self.parameters[name].validate(_v):
                    logger.warning(f"load_config参数非法拒绝: {name}={_v!r}")
                    return False
                _pending[name] = _v
            for name, _v in _pending.items():
                self.parameters[name].value = _v

            # 加载元数据
            self.metadata.update(config.get('metadata', {}))

            self.last_updated = datetime.now()
            self._clear_cache()

            return True
        except Exception as e:
            logger.info(f"Failed to load strategy config: {e}")
            return False

    def get_cache_key(self, data: pd.DataFrame) -> str:
        """生成缓存键"""
        # 基于数据哈希和参数生成缓存键
        _dims = f"{list(data.columns)}|{[str(d) for d in data.dtypes]}|{data.shape}|{data.index.dtype}|{list(data.index.astype(str))}"
        data_hash = hashlib.md5(
            (_dims + str(data.values.tobytes())).encode(), usedforsecurity=False).hexdigest()[:16]
        params_hash = hashlib.md5(
            str(self.get_parameters_dict()).encode(), usedforsecurity=False).hexdigest()
        return f"{type(self).__module__}.{type(self).__qualname__}:{self.name}_{data_hash}_{params_hash}"

    def _clear_cache(self):
        """清空缓存"""
        self._cache.clear()

    def __str__(self) -> str:
        return f"{self.__class__.__name__}(name='{self.name}', type='{self.strategy_type.value}', status='{self.status.value}')"

    def __repr__(self) -> str:
        return self.__str__()
