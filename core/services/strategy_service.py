from ..strategy.events import (
    StrategyStartedEvent, StrategyStoppedEvent, StrategyErrorEvent,
    SignalGeneratedEvent, publish_strategy_event,
    EventType
)
from ..strategy_extensions import (
    IStrategyPlugin, StrategyInfo, StrategyContext, PerformanceMetrics,
    Signal, TradeResult, Position, StandardMarketData,
    StrategyType, AssetType, TimeFrame, RiskLevel
)
from ..containers import ServiceContainer
from ..events import EventBus
from ..enums import PluginStatus
from .base_service import BaseService
from core.bool_parsing import strict_bool, is_valid_bool_value
from ..trading.trading_mode import TradingMode, ModeContext
from loguru import logger
import traceback
import os
import psutil
import enum
import time
from datetime import datetime
"""
策略服务

提供策略插件管理、回测、优化等功能。
支持多种策略框架（FactorWeave-Quant、Backtrader、自定义等）。
"""

import json
import os
import sys
import asyncio
from pathlib import Path
from typing import Dict, Any, List, Optional, Union, Tuple, Callable
from datetime import datetime, timedelta
from dataclasses import dataclass, field, asdict
from enum import Enum
import uuid
import numpy as np
import pandas as pd
import threading

# 修复：确保项目根目录在 Python 路径中，以便导入 strategies 模块
_project_root = Path(__file__).parent.parent.parent
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))


class BacktestStatus(Enum):
    """回测状态"""
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"


class OptimizationStatus(Enum):
    """优化状态"""
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"


class PluginInfo:
    """插件信息类，用于管理插件生命周期"""
    def __init__(self, plugin_id: str, plugin: IStrategyPlugin, plugin_type: str):
        self.plugin_id = plugin_id
        self.plugin = plugin
        self.plugin_type = plugin_type
        self.status = PluginStatus.CREATED
        self.created_at = datetime.now()
        self.initialized_at = None
        self.last_used_at = None
        self.usage_count = 0
        self.error_count = 0
        self.last_error = None


@dataclass
class StrategyConfig:
    """策略配置"""
    strategy_id: str
    plugin_type: str  # 'factorweave', 'backtrader', 'custom'
    parameters: Dict[str, Any]
    enabled: bool = False  # 缺失不得默认启用复活
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)
    metadata: Dict[str, Any] = field(default_factory=dict)
    def __post_init__(self):
        self.enabled = strict_bool(self.enabled)
    # 分组和标签（从metadata中提取的便捷字段）
    @property
    def group(self) -> str:
        return self.metadata.get('group', 'default')
    
    @property
    def tags(self) -> List[str]:
        return list(self.metadata.get('tags', []) or [])


@dataclass
class StrategyGroup:
    """策略分组"""
    group_id: str
    name: str
    description: str = ""
    color: str = "#3B82F6"  # 默认蓝色
    icon: Optional[str] = None
    created_at: datetime = field(default_factory=datetime.now)
    is_builtin: bool = False
    owner_id: Optional[str] = None  # None=builtin/local; tenant id=private


@dataclass
class StrategyTemplate:
    """策略模板"""
    template_id: str
    name: str
    description: str
    plugin_type: str
    default_parameters: Dict[str, Any]
    parameter_descriptions: Dict[str, str] = field(default_factory=dict)
    tags: List[str] = field(default_factory=list)
    category: str = "general"
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)
    is_builtin: bool = False
    icon: Optional[str] = None
    owner_id: Optional[str] = None  # None=builtin/local; tenant id=private


@dataclass
class BacktestTask:
    """回测任务"""
    task_id: str
    strategy_config: StrategyConfig
    market_data: StandardMarketData
    context: StrategyContext
    status: BacktestStatus = BacktestStatus.PENDING
    progress: float = 0.0
    result: Optional[PerformanceMetrics] = None
    error_message: Optional[str] = None
    created_at: datetime = field(default_factory=datetime.now)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    cancel_requested: bool = False


@dataclass
class OptimizationTask:
    """优化任务"""
    task_id: str
    strategy_config: StrategyConfig
    optimization_params: Dict[str, Any]
    market_data: StandardMarketData
    context: StrategyContext
    status: OptimizationStatus = OptimizationStatus.PENDING
    progress: float = 0.0
    best_parameters: Optional[Dict[str, Any]] = None
    best_performance: Optional[PerformanceMetrics] = None
    optimization_history: List[Dict[str, Any]] = field(default_factory=list)
    error_message: Optional[str] = None
    created_at: datetime = field(default_factory=datetime.now)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    cancel_requested: bool = False


class StrategyService(BaseService):
    """
    策略服务

    负责：
    1. 策略插件管理和注册
    2. 策略配置管理
    3. 策略回测服务
    4. 策略优化服务
    5. 策略评估和性能分析
    6. 策略模板管理
    """

    def __init__(self,
                 event_bus: Optional[EventBus] = None,
                 config: Optional[Dict[str, Any]] = None,
                 **kwargs):
        """初始化策略服务"""
        super().__init__(event_bus=event_bus, **kwargs)
        self._config = config or {}

        # 策略插件管理
        self._strategy_plugins: Dict[str, PluginInfo] = {}  # 使用PluginInfo管理插件生命周期
        self._plugin_factories: Dict[str, Callable[[], IStrategyPlugin]] = {}  # 插件工厂映射
        self._plugin_info_cache: Dict[str, Dict[str, Any]] = {}  # 插件信息缓存，避免重复创建实例
        
        # 插件实例池管理
        self._plugin_instance_pool: Dict[str, List[IStrategyPlugin]] = {}  # 插件实例池，按插件类型分组
        self._instance_pool_max_size: int = 5  # 每种插件类型的最大实例数
        self._instance_pool_timeout: int = 300  # 实例在池中的最大空闲时间（秒）
        self._instance_last_used: Dict[str, float] = {}  # 实例最后使用时间映射
        self._instance_mutex = threading.RLock()  # 实例池操作的线程锁

        # 策略配置管理
        self._strategy_configs: Dict[tuple, StrategyConfig] = {}  # R6 (owner,id) 复合键, owner ''=本地/内置
        self._config_lock = threading.RLock()  # 配置增删改竞态锁(API线程池并发)

        # 回测管理
        self._backtest_tasks: Dict[str, BacktestTask] = {}
        self._running_backtests: Dict[str, asyncio.Task] = {}

        # 优化管理
        self._optimization_tasks: Dict[str, OptimizationTask] = {}
        self._running_optimizations: Dict[str, asyncio.Task] = {}

        # 性能缓存
        self._performance_cache: Dict[str, PerformanceMetrics] = {}
        
        # 策略模板管理
        self._strategy_templates: Dict[tuple, StrategyTemplate] = {}  # R6 (owner,id) 复合键
        
        # 策略分组管理
        self._strategy_groups: Dict[tuple, StrategyGroup] = {}  # R6 (owner,id) 复合键
        
        # 插件生命周期管理
        self._plugin_cleanup_interval = 300  # 插件清理间隔（秒）
        self._plugin_idle_timeout = 3600  # 插件空闲超时（秒）
        self._cleanup_timer = None
        self._cleanup_stop_event = threading.Event()

        # 服务状态 - 基于系统资源的动态并发控制
        self._max_concurrent_backtests = 3
        self._max_concurrent_optimizations = 1
        
        # 超时控制配置
        self._backtest_timeout_seconds = self._config.get('backtest_timeout_seconds', 300)
        self._optimization_timeout_seconds = self._config.get('optimization_timeout_seconds', 600)
        
        # 初始更新并发限制
        self._update_concurrent_limits()

        # 初始化
        self._load_strategy_plugins()
        # R292 修复: 删除 __init__ 中的 _load_strategy_configs() 重复调用 —
        # _do_initialize (L326) 会再次加载, 导致 StrategyConfigsLoadedEvent
        # 11ms 内双发布 (第二次被 event_bus 0.5s 去重窗口吞掉) + 冗余 DB 查询。
        # resolve(StrategyService) (service_bootstrap:1708) 后立即 initialize(),
        # 中间无 _strategy_configs 读取, 删除安全。
        self._load_builtin_templates()
        self._load_builtin_groups()
        self._template_store_path = Path(self._config.get('template_store_path', 'data/strategy_templates_groups.json'))
        self._template_lock = threading.RLock()
        self._load_custom_templates_groups()
        
    def _update_concurrent_limits(self):
        """根据系统资源动态调整并发限制"""
        try:
            # 获取CPU核心数
            cpu_count = os.cpu_count() or 4
            # 获取可用内存（GB）
            available_mem_gb = psutil.virtual_memory().available / (1024 ** 3)
            # 获取CPU使用率
            cpu_usage = psutil.cpu_percent(interval=0.1)
            # 获取内存使用率
            mem_usage = psutil.virtual_memory().percent
            
            # 基于资源使用情况动态调整并发数
            # CPU核心数是主要参考因素
            base_backtests = max(1, cpu_count // 2)
            base_optimizations = max(1, cpu_count // 4)
            
            # 根据系统负载调整
            load_factor = 1.0
            if cpu_usage > 70 or mem_usage > 80:
                # 高负载时降低并发
                load_factor = 0.5
            elif cpu_usage > 50 or mem_usage > 60:
                # 中等负载时保持默认
                load_factor = 0.8
            # 低负载时可以提高并发
            elif cpu_usage < 30 and mem_usage < 40:
                load_factor = 1.5
            
            # 计算最终并发限制
            self._max_concurrent_backtests = max(1, int(base_backtests * load_factor))
            self._max_concurrent_optimizations = max(1, int(base_optimizations * load_factor))
            
            logger.debug(f"动态调整并发限制: 回测={self._max_concurrent_backtests}, 优化={self._max_concurrent_optimizations}, CPU={cpu_usage:.1f}%, 内存={mem_usage:.1f}%, 可用内存={available_mem_gb:.1f}GB")
            
        except Exception as e:
            logger.error(f"更新并发限制失败: {e}")
            # 发生错误时使用保守的默认值
            self._max_concurrent_backtests = 3
            self._max_concurrent_optimizations = 1

    def _call_generate_signals(self, plugin, market_data_df, context) -> List:
        """
        智能调用策略插件的generate_signals方法，支持不同签名的插件

        Args:
            plugin: 策略插件实例
            market_data_df: 市场数据DataFrame
            context: 策略上下文

        Returns:
            List: 交易信号列表
        """
        import inspect

        # 信号故障契约:插件异常/数据不足须置 last_signal_error,
        # 与真实无信号区分;故障不得包装成无交易 COMPLETED/可评估
        try:
            plugin.last_signal_error = None
        except Exception:
            pass
        try:
            sig = inspect.signature(plugin.generate_signals)
            params = list(sig.parameters.keys())
            logger.debug(f"策略插件 {plugin.__class__.__name__} 的 generate_signals 方法参数: {params}")

            if len(params) == 2:
                logger.debug(f"调用 2 参数版本: generate_signals(data, context)")
                return self._check_signal_result(plugin, plugin.generate_signals(market_data_df, context))
            elif len(params) == 1:
                logger.debug(f"调用 1 参数版本: generate_signals(data)")
                return self._check_signal_result(plugin, plugin.generate_signals(market_data_df))
            else:
                logger.warning(f"未知参数数量: {len(params)}，尝试 2 参数调用")
                return self._check_signal_result(plugin, plugin.generate_signals(market_data_df, context))

        except (ValueError, TypeError) as e:
            logger.warning(f"签名检查失败，使用回退调用: {e}")
            try:
                return self._check_signal_result(plugin, plugin.generate_signals(market_data_df, context))
            except TypeError as e2:
                logger.warning(f"2参数调用失败，尝试1参数: {e2}")
                return self._check_signal_result(plugin, plugin.generate_signals(market_data_df))

    @staticmethod
    def _check_signal_result(plugin, signals):
        err = getattr(plugin, 'last_signal_error', None)
        if err:
            raise RuntimeError(f"信号生成故障: {err}")
        if signals is None:
            raise RuntimeError("信号生成返回 None(故障,非真实无信号)")
        return signals

    def _do_initialize(self) -> None:
        """初始化策略服务"""
        try:
            # 加载策略插件
            self._load_strategy_plugins()
            # 加载策略配置
            self._load_strategy_configs()
            
            # 启动插件清理定时器
            self._start_plugin_cleanup_timer()
            
            logger.info("Strategy service initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize strategy service: {e}")
            raise

    def _load_strategy_plugins(self) -> None:
        """加载策略插件"""
        try:
            # 注册内置策略插件工厂
            self._register_builtin_plugin_factories()

            logger.info(f"已注册 {len(self._plugin_factories)} 个策略插件工厂")

        except Exception as e:
            logger.error(f"加载策略插件失败: {e}")

    def _register_builtin_plugin_factories(self) -> None:
        """注册内置策略插件工厂"""
        try:
            # FactorWeave策略插件（无hikyuu依赖）
            try:
                from plugins.strategies.adaptive_strategy import create_adaptive_pandas_strategy
                self._plugin_factories['factorweave'] = lambda: create_adaptive_pandas_strategy()
                # 移除'hikyuu'键，所有调用使用factorweave
            except ImportError:
                logger.warning("FactorWeave策略插件不可用")

            # Backtrader策略插件
            try:
                from plugins.strategies.backtrader_strategy_plugin import BacktraderStrategyPlugin
                self._plugin_factories['backtrader'] = lambda: BacktraderStrategyPlugin()
            except ImportError:
                logger.warning("Backtrader策略插件不可用")

            # 20字段标准策略插件 (New)
            # 20字段标准复权价格动量策略插件
            try:
                from plugins.strategies.adj_momentum_plugin import AdjMomentumPlugin
                self._plugin_factories['adj_momentum'] = lambda: AdjMomentumPlugin()
                logger.info("复权价格动量策略插件已注册")
            except ImportError:
                logger.warning("复权价格动量策略插件不可用")
            except Exception as e:
                logger.error(f"注册复权价格动量策略插件失败: {e}")
            
            # 20字段标准VWAP均值回归策略插件
            try:
                from plugins.strategies.vwap_reversion_plugin import VWAPReversionPlugin
                self._plugin_factories['vwap_reversion'] = lambda: VWAPReversionPlugin()
                logger.info("VWAP均值回归策略插件已注册")
            except ImportError:
                logger.warning("VWAP均值回归策略插件不可用")
            except Exception as e:
                logger.error(f"注册VWAP均值回归策略插件失败: {e}")

            # 自定义策略插件
            try:
                from plugins.strategies.custom_strategy_plugin import CustomStrategyPlugin
                self._plugin_factories['custom'] = lambda: CustomStrategyPlugin()
            except ImportError:
                logger.warning("自定义策略插件不可用")

            # 均值回归策略插件
            try:
                from plugins.strategies.mean_reversion_strategy import MeanReversionStrategyPlugin
                self._plugin_factories['mean_reversion'] = lambda: MeanReversionStrategyPlugin()
                logger.info("均值回归策略插件已注册")
            except ImportError:
                logger.warning("均值回归策略插件不可用")
            except Exception as e:
                logger.error(f"注册均值回归策略插件失败: {e}")

        except Exception as e:
            logger.error(f"注册内置策略插件工厂失败: {e}")


    # 租户存储上限(单项字节/tags/batch): 防单租户用超大 JSON/tags 撑爆内存与 DB。
    MAX_CONFIG_BYTES = 256 * 1024
    MAX_TEMPLATE_BYTES = 256 * 1024
    MAX_GROUP_BYTES = 64 * 1024
    MAX_TAGS_PER_CONFIG = 50
    MAX_TAG_CHARS = 64
    MAX_BATCH_IDS = 200
    _CONFIG_COLUMNS = ("owner_id", "strategy_id", "plugin_type", "parameters",
                       "enabled", "created_at", "updated_at", "metadata")

    @staticmethod
    def _serialized_bytes(obj) -> Optional[int]:
        try:
            return len(json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"))
        except (TypeError, ValueError):
            return None

    @classmethod
    def _config_within_cap(cls, config) -> bool:
        size = cls._serialized_bytes(
            {"parameters": config.parameters, "metadata": config.metadata})
        return size is not None and size <= cls.MAX_CONFIG_BYTES

    @classmethod
    def _item_within_cap(cls, item, cap: int) -> bool:
        try:
            size = cls._serialized_bytes(asdict(item))
        except Exception:
            return False
        return size is not None and size <= cap

    @classmethod
    def _clean_tags(cls, tags) -> Optional[List[str]]:
        """校验并去重 tags; 不合法/超限返回 None(调用方报失败, 不部分写入)。"""
        if not isinstance(tags, (list, tuple)) or len(tags) > cls.MAX_TAGS_PER_CONFIG:
            return None
        out = []
        for tag in tags:
            if (not isinstance(tag, str) or not tag.strip()
                    or len(tag.strip()) > cls.MAX_TAG_CHARS):
                return None
            if tag.strip() not in out:
                out.append(tag.strip())
        return out

    def _get_database_service(self):
        # 可注入(self._database_service, 测试/装配用); 否则走服务容器。
        injected = getattr(self, "_database_service", None)
        if injected is not None:
            return injected
        from ..containers.service_container import get_service_container
        from .database_service import DatabaseService
        return get_service_container().resolve(DatabaseService)

    def _persist_strategy_configs(self, items, delete_keys=()) -> bool:
        """策略配置统一持久化入口: 一事务 upsert items + 删除 delete_keys。

        items: [(key, StrategyConfig)]; delete_keys: [(owner, strategy_id)]。
        任一步失败回滚事务并返回 False —— 调用方必须回滚内存并报失败,
        不得假成功(重启后配置消失/复活)。
        """
        try:
            database_service = self._get_database_service()
            if database_service is None:
                logger.error("持久化策略配置失败: 数据库服务不可用")
                return False
            upsert = """
                INSERT INTO strategy_configs (
                    owner_id, strategy_id, plugin_type, parameters, enabled,
                    created_at, updated_at, metadata
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id, strategy_id) DO UPDATE SET
                    plugin_type = excluded.plugin_type,
                    parameters = excluded.parameters,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at,
                    metadata = excluded.metadata
            """
            with database_service.get_connection("strategy_sqlite") as conn:
                try:
                    for key, config in items:
                        conn.execute(upsert, (
                            key[0], config.strategy_id, config.plugin_type,
                            json.dumps(config.parameters, ensure_ascii=False),
                            strict_bool(config.enabled),
                            config.created_at.isoformat(),
                            config.updated_at.isoformat(),
                            json.dumps(config.metadata, ensure_ascii=False)))
                    for key in delete_keys:
                        conn.execute(
                            "DELETE FROM strategy_configs "
                            "WHERE owner_id = ? AND strategy_id = ?",
                            (key[0], key[1]))
                        # 源自 strategies 表的配置删后重启复活: 同步停用
                        try:
                            conn.execute(
                                "UPDATE strategies SET is_active = 0 "
                                "WHERE id = ?", (key[1],))
                        except Exception as _de:
                            if 'no such table' not in str(_de).lower() and 'does not exist' not in str(_de).lower():
                                raise  # 锁/schema错误回滚,不假删除后重启复活
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
            return True
        except Exception as e:
            logger.error(f"持久化策略配置失败: {e}")
            return False

    @staticmethod
    def _row_dict(columns, row) -> Dict[str, Any]:
        # 按列名解析: dict 行直用, tuple/list 行与显式列名 zip(列序变化不串位)。
        if isinstance(row, dict):
            return row
        return dict(zip(columns, row))

    def _load_strategy_configs(self) -> None:
        """从数据库加载策略配置，发布策略配置加载完成事件"""
        self._load_degraded = False
        self._load_error = None
        self._load_at = datetime.now()
        self._load_skipped_rows = 0
        self._load_default_generated = False
        try:
            try:
                database_service = self._get_database_service()
                logger.info("成功获取数据库服务")
                
                # 从数据库加载策略配置
                logger.info("尝试从数据库加载策略配置")
                
                # 显式列名(表首列 owner_id): SELECT * 按下标解析会整体错位
                sql = ("SELECT owner_id, strategy_id, plugin_type, parameters, "
                       "enabled, created_at, updated_at, metadata "
                       "FROM strategy_configs")
                with database_service.get_connection("strategy_sqlite") as conn:
                    db_configs = conn.execute(sql)
                
                logger.info(f"从 strategy_configs 表查询到 {len(db_configs)} 个策略配置")
                
                if db_configs:
                    # 转换数据库配置为 StrategyConfig 对象
                    for row in db_configs:
                        try:
                            rec = self._row_dict(self._CONFIG_COLUMNS, row)
                            # iter223B: DB 回读严格解析,重复键翻参数
                            # (stop_loss 0.05->0.9)/NaN 整行拒绝跳过标 degraded
                            from core.strict_json import (
                                strict_json_loads as _sj223,
                                reject_nonfinite_values as _rnf223)
                            parameters = rec.get("parameters") or {}
                            if isinstance(parameters, str):
                                parameters = _sj223(parameters)
                            metadata = rec.get("metadata") or {}
                            if isinstance(metadata, str):
                                metadata = _sj223(metadata)
                            if not isinstance(parameters, dict):
                                raise ValueError('parameters非dict拒绝该行')
                            if not isinstance(metadata, dict):
                                raise ValueError('metadata非dict拒绝该行')
                            _rnf223(parameters); _rnf223(metadata)
                            # owner 全别名互核:rec 列与 metadata 内
                            # owner_id/owner/tenant_id 任一冲突整行拒绝,
                            # 不取首不以空值洗掉租户归属
                            _owners = []
                            for _src in (rec, metadata):
                                for _k in ("owner_id", "owner", "tenant_id"):
                                    if _k in _src and _src[_k] is not None:
                                        _v = _src[_k]
                                        if isinstance(_v, bool) or not isinstance(_v, (str, int)):
                                            raise ValueError(f'owner别名类型非法拒绝: {_k}={_v!r}')
                                        _owners.append(str(_v).strip())
                            if len(set(_owners)) > 1:
                                raise ValueError(f'owner别名冲突拒绝该行: {_owners!r}')
                            owner_id = _owners[0] if _owners and _owners[0] else None
                            if owner_id:
                                metadata["owner_id"] = owner_id
                            else:
                                metadata.pop("owner_id", None)
                            for _k in ("owner", "tenant_id"):
                                metadata.pop(_k, None)
                            def _dt(v):
                                return v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
                            strategy_config = StrategyConfig(
                                strategy_id=rec["strategy_id"],
                                plugin_type=rec["plugin_type"],
                                parameters=parameters,
                                enabled=(rec.get("enabled") is True or rec.get("enabled") == 1 or str(rec.get("enabled")).lower() in ("true","1")),  # 缺失/字符串false不复活启用
                                created_at=_dt(rec["created_at"]),
                                updated_at=_dt(rec["updated_at"]),
                                metadata=metadata)
                            self._strategy_configs[
                                self._key(owner_id, rec["strategy_id"])] = strategy_config
                        except Exception as e_row:
                            # 单行损坏只跳过该行, 不拖垮整表加载; 但须标降级,
                            # 且该 id 不得被 strategies 活跃行重建为启用副本
                            self._load_skipped_rows += 1
                            self._load_degraded = True
                            _bad_id = None
                            try:
                                _bad_id = str(self._row_dict(
                                    self._CONFIG_COLUMNS, row).get("strategy_id"))
                            except Exception:
                                pass
                            if _bad_id and _bad_id != "None":
                                self.__dict__.setdefault(
                                    '_load_skipped_ids', set()).add(_bad_id)
                            logger.warning(f"跳过损坏的策略配置行: {e_row}")
                    
                    logger.info(f"从 strategy_configs 表加载到 {len(self._strategy_configs)} 个策略配置")
                
                # 额外步骤：从 strategies 表加载已注册策略并生成配置
                logger.info("尝试从 strategies 表加载已注册策略")
                sql = """SELECT id, name, strategy_type, version, author, description,
                              category, created_at, updated_at, is_active, metadata, class_path
                       FROM strategies WHERE is_active = 1"""
                with database_service.get_connection("strategy_sqlite") as conn:
                    registered_strategies = conn.execute(sql)
                
                logger.info(f"从 strategies 表查询到 {len(registered_strategies)} 个已注册策略")
                
                # 为每个已注册策略创建配置
                for strategy in registered_strategies:
                    strategy_dict = self._row_dict(
                        ('id','name','strategy_type','version','author','description',
                         'category','created_at','updated_at','is_active','metadata','class_path'),
                        strategy)
                    strategy_id = str(strategy_dict['id'])
                    strategy_name = strategy_dict['name']
                    strategy_type = strategy_dict['strategy_type']
                    author = strategy_dict.get('author', '')
                    description = strategy_dict.get('description', '')
                    
                    try:
                        metadata = strategy_dict.get('metadata', {})
                        if isinstance(metadata, str):
                            from core.strict_json import strict_json_loads as _sj223b
                            metadata = _sj223b(metadata) if metadata else {}
                        if not isinstance(metadata, dict):
                            raise ValueError('metadata非dict')
                        from core.strict_json import reject_nonfinite_values as _rnf223b
                        _rnf223b(metadata)
                    except Exception as _e_meta:
                        # iter223B: 重复键/NaN 元数据不得空字典洗白后
                        # 重建为 enabled=True 副本,跳过该行标 degraded
                        self._load_skipped_rows += 1
                        self._load_degraded = True
                        self.__dict__.setdefault(
                            '_load_skipped_ids', set()).add(strategy_id)
                        logger.warning(f"策略 {strategy_name} 元数据严格解析失败,跳过: {_e_meta}")
                        continue
                    
                    parameters = metadata.get('parameters', {})
                    
                    # 跳过已存在的策略(跨所有 owner 查,防租户禁用被启用副本遮蔽;
                    # 损坏行跳过的 id 同样不得重建启用)
                    if (any(k[1] == strategy_id for k in self._strategy_configs)
                            or strategy_id in getattr(self, '_load_skipped_ids', set())):
                        logger.info(f"策略 {strategy_name} (ID: {strategy_id}) 已存在配置，跳过")
                        continue
                    
                    # 根据策略类型确定plugin_type
                    plugin_type = "custom"
                    if strategy_type.lower() in ["momentum", "trend"]:
                        plugin_type = "factorweave"
                    elif strategy_type.lower() in ["reversion", "volatility"]:
                        plugin_type = "vwap_reversion"
                    
                    # 创建策略配置
                    strategy_config = StrategyConfig(
                        strategy_id=strategy_id,
                        plugin_type=plugin_type,
                        parameters=parameters,
                        enabled=True,
                        created_at=datetime.now(),
                        updated_at=datetime.now(),
                        metadata={
                            "description": description,
                            "author": author,
                            "name": strategy_name,
                            "plugin_type": plugin_type,
                            "strategy_type": strategy_type
                        }
                    )
                    
                    self._strategy_configs[self._key(None, strategy_id)] = strategy_config
                    logger.info(f"为已注册策略 {strategy_name} (ID: {strategy_id}) 创建配置")
                
                # 如果仍然没有策略配置，生成默认策略
                if not self._strategy_configs:
                    logger.info("没有找到任何策略配置，生成默认策略")
                    self._generate_default_strategies()
                    
            except Exception as e_db:
                logger.warning(f"从数据库加载策略配置失败，生成禁用默认策略: {e_db}")
                self._load_degraded = True
                self._load_error = str(e_db)
                self._generate_default_strategies()
        except Exception as e_container:
            logger.warning(f"获取服务容器失败，生成禁用默认策略: {e_container}")
            self._load_degraded = True
            self._load_error = str(e_container)
            self._generate_default_strategies()
            
        logger.info(f"已加载 {len(self._strategy_configs)} 个策略配置")
        
        # 发布策略配置加载完成事件
        from ..events import StrategyConfigsLoadedEvent
        from ..events.event_bus import get_event_bus
        event_bus = get_event_bus()
        event_bus.publish(StrategyConfigsLoadedEvent(
            config_count=len(self._strategy_configs),
            degraded=bool(getattr(self, '_load_degraded', False)),
            load_error=getattr(self, '_load_error', None),
            default_generated=bool(getattr(self, '_load_default_generated', False)),
            skipped_rows=int(getattr(self, '_load_skipped_rows', 0) or 0),
        ))

    def _generate_default_strategies(self) -> None:
        """从注册的插件自动生成默认策略，完善插件集成"""
        logger.info("开始自动生成默认策略")
        
        # 获取所有已注册的插件类型
        plugin_types = self.get_available_plugin_types()
        logger.info(f"已注册的插件类型: {plugin_types}")
        
        # 为每个插件类型生成一个默认策略
        generated_count = 0
        for plugin_type in plugin_types:
            strategy_id = f"default_{plugin_type}"
            
            # 如果策略已存在，跳过
            if self._key(None, strategy_id) in self._strategy_configs:
                logger.info(f"策略 {strategy_id} 已存在，跳过")
                continue
            
            # 基于插件类型生成默认参数，不依赖插件信息
            default_params = {}
            
            # 为不同插件类型设置特定的默认参数
            if plugin_type == 'adj_momentum':
                default_params = {
                    'lookback_period': 20,
                    'top_n': 10,
                    'signal_strength_threshold': 0.01
                }
            elif plugin_type == 'vwap_reversion':
                default_params = {
                    'deviation_threshold': 0.02,
                    'hold_period': 3,
                    'min_turnover_rate': 0.5
                }
            elif plugin_type == 'factorweave':
                default_params = {
                    'strategy_type': 'momentum',
                    'lookback_period': 20
                }
            elif plugin_type == 'backtrader':
                default_params = {
                    'strategy_class': 'SimpleMovingAverageStrategy',
                    'fast_period': 5,
                    'slow_period': 20
                }
            elif plugin_type == 'custom':
                default_params = {
                    'custom_params': {}
                }
            
            logger.info(f"为插件 {plugin_type} 设置默认参数: {default_params}")
            
            # 创建默认策略配置
            self._load_default_generated = True
            metadata = {
                'degraded_default': True,
                'name': f"默认 {plugin_type} 策略",
                'description': f"默认 {plugin_type} 策略",
                'author': 'system',
                'created_at': datetime.now().isoformat(),
                'generated_from_plugin': plugin_type
            }
            
            # 直接创建策略配置
            # 默认策略一律禁用生成(迭代72): 加载失败/无配置不得凭空启用交易策略
            default_config = self.create_strategy_config(
                strategy_id=strategy_id,
                plugin_type=plugin_type,
                parameters=default_params,
                metadata=metadata,
                enabled=False
            )
            
            if default_config:
                logger.info(f"生成默认策略: {strategy_id}")
                generated_count += 1
            else:
                logger.warning(f"生成默认策略 {strategy_id} 失败")

        logger.info(f"自动生成了 {generated_count} 个默认策略，当前共有 {len(self._strategy_configs)} 个策略配置")

    # 策略插件管理
    def register_strategy_plugin(self, plugin_type: str, plugin_factory: Callable[[], IStrategyPlugin]) -> bool:
        """注册策略插件工厂"""
        try:
            _replacing = plugin_type in self._plugin_factories
            self._plugin_factories[plugin_type] = plugin_factory
            if _replacing:
                # 重注册清旧信息缓存+旧实例池,旧工厂产物不得冒充新版
                self._plugin_info_cache.pop(plugin_type, None)
                for _inst in self._plugin_instance_pool.pop(plugin_type, []):
                    if hasattr(_inst, 'destroy') and not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_inst.destroy(), none_ok=True):
                        self.last_unregister_error = f'{plugin_type}: old pool destroy unconfirmed'
                    self._instance_last_used.pop(id(_inst), None)
            logger.info(f"策略插件工厂已注册: {plugin_type}")
            return True

        except Exception as e:
            logger.error(f"注册策略插件工厂失败: {e}")
            return False

    def unregister_strategy_plugin(self, plugin_type: str) -> bool:
        """注销策略插件工厂: 先确认销毁再删工厂,失败保留可重试收尾"""
        try:
            _tomb = self.__dict__.setdefault('_unregister_tombstones', set())
            if plugin_type not in self._plugin_factories and plugin_type not in _tomb:
                logger.warning(f"策略插件工厂不存在: {plugin_type}")
                return False
            plugins_to_remove = [pid for pid, plugin in self._strategy_plugins.items()
                                 if pid.startswith(f"{plugin_type}_")]
            for plugin_id in plugins_to_remove:
                _pi = self._strategy_plugins[plugin_id]
                if hasattr(_pi.plugin, 'destroy') and not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_pi.plugin.destroy(), none_ok=True):
                    _tomb.add(plugin_type)
                    self.last_unregister_error = f'{plugin_id}: destroy unconfirmed'
                    logger.error(f"插件销毁未确认,保留工厂与实例可重试: {plugin_id}")
                    return False
                del self._strategy_plugins[plugin_id]
            for _inst in list(self._plugin_instance_pool.get(plugin_type, [])):
                if hasattr(_inst, 'destroy') and not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_inst.destroy(), none_ok=True):
                    _tomb.add(plugin_type)
                    self.last_unregister_error = f'{plugin_type}: pool destroy unconfirmed'
                    return False
                self._plugin_instance_pool[plugin_type].remove(_inst)
                self._instance_last_used.pop(id(_inst), None)
            self._plugin_instance_pool.pop(plugin_type, None)
            self._plugin_info_cache.pop(plugin_type, None)
            self._plugin_factories.pop(plugin_type, None)
            _tomb.discard(plugin_type)
            logger.info(f"策略插件工厂已注销: {plugin_type}")
            return True
        except Exception as e:
            logger.error(f"注销策略插件工厂失败: {e}")
            return False

    def get_available_plugin_types(self) -> List[str]:
        """获取可用的策略插件类型"""
        return list(self._plugin_factories.keys())

    def create_strategy_plugin(self, plugin_type: str) -> Optional[IStrategyPlugin]:
        """创建策略插件实例"""
        try:
            if plugin_type not in self._plugin_factories:
                logger.error(f"策略插件类型不存在: {plugin_type}")
                return None
            if len(self._strategy_plugins) >= 512:
                logger.error("策略插件登记超512上限拒绝创建")
                return None

            # 生成插件ID
            plugin_id = f"{plugin_type}_{uuid.uuid4().hex[:8]}"
            
            # 从实例池获取插件实例
            plugin = self._get_from_instance_pool(plugin_type)
            
            # 如果实例池没有可用实例，则创建新实例
            if not plugin:
                plugin = self._plugin_factories[plugin_type]()
                logger.debug(f"创建新策略插件实例: {plugin_id}")
            else:
                logger.debug(f"使用实例池中的策略插件实例: {plugin_id}")
            
            # 创建PluginInfo对象管理插件生命周期
            plugin_info = PluginInfo(plugin_id, plugin, plugin_type)
            plugin_info.status = PluginStatus.INITIALIZED
            plugin_info.initialized_at = datetime.now()
            plugin_info.last_used_at = datetime.now()
            
            self._strategy_plugins[plugin_id] = plugin_info

            logger.info(f"策略插件实例已创建: {plugin_id}")
            return plugin

        except Exception as e:
            logger.error(f"创建策略插件实例失败: {e}")
            return None

    def _release_strategy_plugin(self, plugin) -> None:
        """优化循环用完归还:摘登记+回实例池,不累积1小时"""
        if plugin is None:
            return
        for _pid, _info in list(self._strategy_plugins.items()):
            if _info.plugin is plugin:
                del self._strategy_plugins[_pid]
                self._return_to_instance_pool(_info.plugin_type, plugin)
                return

    def get_strategy_plugin_info(self, plugin_type: str) -> Optional[Dict[str, Any]]:
        """获取策略插件信息"""
        try:
            # 先从缓存获取，避免重复创建实例
            if plugin_type in self._plugin_info_cache:
                return __import__('copy').deepcopy(self._plugin_info_cache[plugin_type])

            if plugin_type not in self._plugin_factories:
                logger.error(f"策略插件类型不存在: {plugin_type}")
                return None

            # 创建临时插件实例获取信息
            plugin = None
            try:
                plugin = self._plugin_factories[plugin_type]()
                plugin_info = plugin.plugin_info
                # 缓存插件信息
                self._plugin_info_cache[plugin_type] = __import__('copy').deepcopy(plugin_info)
                return __import__('copy').deepcopy(plugin_info)
            finally:
                # 释放临时插件资源
                if plugin and hasattr(plugin, 'destroy'):
                    if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(plugin.destroy(), none_ok=True):
                        logger.warning(f"临时插件destroy未确认: {plugin_type}")
                        self.last_unregister_error = f'{plugin_type}: temp destroy unconfirmed'

        except Exception as e:
            logger.error(f"获取策略插件信息失败: {e}")
            return None
    
    def _get_from_instance_pool(self, plugin_type: str) -> Optional[IStrategyPlugin]:
        """从实例池获取插件实例"""
        with self._instance_mutex:
            # 检查插件类型是否在实例池中
            if plugin_type not in self._plugin_instance_pool or not self._plugin_instance_pool[plugin_type]:
                return None
            
            # 获取最近使用的实例
            instance = self._plugin_instance_pool[plugin_type].pop()
            instance_id = id(instance)
            
            # 更新最后使用时间
            self._instance_last_used[instance_id] = time.time()
            
            logger.debug(f"从实例池获取插件实例: {plugin_type}_{instance_id}")
            return instance
    
    def _return_to_instance_pool(self, plugin_type: str, instance: IStrategyPlugin) -> None:
        """将插件实例归还到实例池"""
        with self._instance_mutex:
            # 检查实例是否有效
            if instance is None:
                return
            
            instance_id = id(instance)
            current_time = time.time()
            
            # 检查实例是否超过最大空闲时间
            if instance_id in self._instance_last_used:
                idle_time = current_time - self._instance_last_used[instance_id]
                if idle_time > self._instance_pool_timeout:
                    # 实例已过期，销毁
                    if hasattr(instance, 'destroy') and not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(instance.destroy(), none_ok=True):
                        logger.warning(f"过期实例destroy未确认: {plugin_type}_{instance_id}")
                        self.last_unregister_error = f'{plugin_type}: expired destroy unconfirmed'
                    if instance_id in self._instance_last_used:
                        del self._instance_last_used[instance_id]
                    logger.debug(f"插件实例已过期，销毁: {plugin_type}_{instance_id}")
                    return
            
            # 初始化实例池列表
            if plugin_type not in self._plugin_instance_pool:
                self._plugin_instance_pool[plugin_type] = []
            
            # 检查实例池是否已满
            if len(self._plugin_instance_pool[plugin_type]) >= self._instance_pool_max_size:
                # 实例池已满，销毁实例
                if hasattr(instance, 'destroy') and not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(instance.destroy(), none_ok=True):
                    logger.warning(f"池满实例destroy未确认: {plugin_type}_{instance_id}")
                    self.last_unregister_error = f'{plugin_type}: pool-full destroy unconfirmed'
                if instance_id in self._instance_last_used:
                    del self._instance_last_used[instance_id]
                logger.debug(f"实例池已满，销毁插件实例: {plugin_type}_{instance_id}")
                return
            
            # 将实例添加到实例池
            self._plugin_instance_pool[plugin_type].append(instance)
            # 更新最后使用时间
            self._instance_last_used[instance_id] = current_time
            
            logger.debug(f"插件实例已归还到实例池: {plugin_type}_{instance_id}")
    
    def _cleanup_instance_pool(self) -> None:
        """清理实例池中的过期实例"""
        with self._instance_mutex:
            current_time = time.time()
            for plugin_type, instances in list(self._plugin_instance_pool.items()):
                # 检查每个实例
                for instance in list(instances):
                    instance_id = id(instance)
                    if instance_id in self._instance_last_used:
                        idle_time = current_time - self._instance_last_used[instance_id]
                        if idle_time > self._instance_pool_timeout:
                            # 实例已过期，销毁
                            if hasattr(instance, 'destroy') and not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(instance.destroy(), none_ok=True):
                                logger.warning(f"清理过期实例destroy未确认保留待重试: {plugin_type}_{instance_id}")
                                self.last_unregister_error = f'{plugin_type}: cleanup destroy unconfirmed'
                                continue
                            instances.remove(instance)
                            del self._instance_last_used[instance_id]
                            logger.debug(f"清理实例池中的过期实例: {plugin_type}_{instance_id}")
            
            # 清理空的实例池
            for plugin_type in list(self._plugin_instance_pool.keys()):
                if not self._plugin_instance_pool[plugin_type]:
                    del self._plugin_instance_pool[plugin_type]
    
    def get_strategy_info(self, plugin_type: str) -> Optional[Any]:
        """获取策略信息，内部创建临时插件实例，使用后自动释放资源"""
        try:
            if plugin_type not in self._plugin_factories:
                logger.error(f"策略插件类型不存在: {plugin_type}")
                return None

            # 从实例池获取或创建临时插件实例
            plugin = self._get_from_instance_pool(plugin_type)
            if not plugin:
                plugin = self._plugin_factories[plugin_type]()
            
            try:
                return plugin.get_strategy_info()
            finally:
                # 将实例归还到实例池
                self._return_to_instance_pool(plugin_type, plugin)

        except Exception as e:
            logger.error(f"获取策略信息失败: {e}")
            return None

    # 策略配置管理

    def create_strategy_config(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._create_strategy_config_locked(*a, **kw)

    def update_strategy_config(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._update_strategy_config_locked(*a, **kw)

    def delete_strategy_config(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._delete_strategy_config_locked(*a, **kw)

    def clone_strategy_config(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._clone_strategy_config_locked(*a, **kw)

    def _create_strategy_config_locked(self,
                               strategy_id: str,
                               plugin_type: str,
                               parameters: Dict[str, Any],
                               metadata: Optional[Dict[str, Any]] = None,
                               owner_id: Optional[str] = None,
                               enabled: bool = False) -> bool:
        """创建策略配置; DB 持久化失败回滚内存并返回 False(不假成功)。"""
        try:
            if not self._valid_id(strategy_id):
                logger.error(f"策略ID不合法: {strategy_id!r}")
                return False
            if not isinstance(parameters, dict) or not isinstance(metadata or {}, dict):
                logger.error("策略 parameters/metadata 必须是 dict")
                return False
            _owner = owner_id if owner_id is not None else (metadata or {}).get('owner_id')
            if _owner is not None and sum(1 for k in self._strategy_configs if k[0] == _owner) >= 200:
                logger.warning(f"租户 {_owner} 策略配置数已达上限200")
                return False
            _k = self._key(_owner, strategy_id)
            if _k in self._strategy_configs:
                logger.error(f"策略配置已存在: {strategy_id}")
                return False
            if plugin_type not in self._plugin_factories:
                logger.error(f"策略插件类型不存在: {plugin_type}")
                return False
            _meta = __import__('copy').deepcopy(metadata or {})
            if _owner is not None:
                _meta['owner_id'] = _owner
            else:
                _meta.pop('owner_id', None)
            if 'tags' in _meta:
                _tags = self._clean_tags(_meta['tags'])
                if _tags is None:
                    logger.warning("策略 tags 不合法或超过上限")
                    return False
                _meta['tags'] = _tags
            config = StrategyConfig(
                strategy_id=strategy_id, plugin_type=plugin_type,
                parameters=__import__('copy').deepcopy(parameters), metadata=_meta,
                enabled=strict_bool(enabled))
            if not self._config_within_cap(config):
                logger.warning(f"策略配置单项超过 {self.MAX_CONFIG_BYTES} 字节上限")
                return False
            self._strategy_configs[_k] = config
            if not self._persist_strategy_configs([(_k, config)]):
                del self._strategy_configs[_k]  # 回滚内存
                return False
            from ..events import StrategyConfigCreatedEvent
            from ..events.event_bus import get_event_bus
            try:
                get_event_bus().publish(StrategyConfigCreatedEvent(
                strategy_id=strategy_id, plugin_type=plugin_type,
                parameters=parameters))
            except Exception as _pe:  # 已落盘,发布失败不翻转成败防重试双写
                self.last_publish_error = str(_pe)
                logger.warning(f'策略配置事件发布失败(已落盘): {_pe}')
            logger.info(f"策略配置已创建: {strategy_id}")
            return True
        except Exception as e:
            logger.error(f"创建策略配置失败: {e}")
            return False

    def _update_strategy_config_locked(self,
                               strategy_id: str,
                               parameters: Optional[Dict[str, Any]] = None,
                               enabled: Optional[bool] = None,
                               metadata: Optional[Dict[str, Any]] = None,
                               owner_id: Optional[str] = None) -> bool:
        """更新策略配置; DB 持久化失败回滚内存并返回 False(不假成功)。"""
        try:
            _k = self._find_key(self._strategy_configs, strategy_id, owner_id)
            if _k is None:
                logger.error(f"策略配置不存在: {strategy_id}")
                return False
            if parameters is not None and not isinstance(parameters, dict):
                return False
            if metadata is not None and not isinstance(metadata, dict):
                return False
            config = self._strategy_configs[_k]
            import copy as _copy
            _old = (_copy.deepcopy(config.parameters), config.enabled,
                    _copy.deepcopy(config.metadata), config.updated_at)
            # 先全校验enabled/tags再改任何字段:失败不得已毒化parameters
            if enabled is not None and not is_valid_bool_value(enabled):
                return False  # 歧义enabled拒绝,不真值强转
            _meta = None
            if metadata is not None:
                _meta = __import__('copy').deepcopy(metadata)
                _meta.pop('owner_id', None)  # owner 由复合键定, 不可经 metadata 改
                if 'tags' in _meta:
                    _tags = self._clean_tags(_meta['tags'])
                    if _tags is None:
                        return False
                    _meta['tags'] = _tags
            if parameters is not None:
                config.parameters.update(__import__('copy').deepcopy(parameters))
            if enabled is not None:
                config.enabled = strict_bool(enabled)
            if _meta is not None:
                config.metadata.update(_meta)
                if _k[0]:
                    config.metadata['owner_id'] = _k[0]
            config.updated_at = datetime.now()
            if (not self._config_within_cap(config)
                    or not self._persist_strategy_configs([(_k, config)])):
                (config.parameters, config.enabled,
                 config.metadata, config.updated_at) = _old  # 回滚内存
                return False
            _persisted = True
            from ..events import StrategyConfigUpdatedEvent
            from ..events.event_bus import get_event_bus
            try:
                get_event_bus().publish(StrategyConfigUpdatedEvent(
                strategy_id=strategy_id, parameters=config.parameters,
                enabled=config.enabled, metadata=config.metadata))
            except Exception as _pe:  # 已落盘,发布失败不翻转成败防重试双写
                self.last_publish_error = str(_pe)
                logger.warning(f'策略配置事件发布失败(已落盘): {_pe}')
            logger.info(f"策略配置已更新: {strategy_id}")
            return True
        except Exception as e:
            # 异常路径同样回滚未落盘的内存改动
            try:
                if '_old' in locals() and 'config' in locals() and not locals().get('_persisted'):
                    (config.parameters, config.enabled,
                     config.metadata, config.updated_at) = _old
            except Exception:
                pass
            logger.error(f"更新策略配置失败: {e}")
            return False

    def _delete_strategy_config_locked(self, strategy_id: str, owner_id: Optional[str] = None) -> bool:
        """删除策略配置; DB 删除失败保留内存并返回 False(不假成功/不复活)。"""
        try:
            _k = self._find_key(self._strategy_configs, strategy_id, owner_id)
            if _k is None:
                logger.error(f"策略配置不存在: {strategy_id}")
                return False
            if not self._persist_strategy_configs([], delete_keys=[_k]):
                return False
            del self._strategy_configs[_k]
            self._cleanup_strategy_tasks(strategy_id)
            from ..events import StrategyConfigDeletedEvent
            from ..events.event_bus import get_event_bus
            try:
                get_event_bus().publish(StrategyConfigDeletedEvent(
                strategy_id=strategy_id))
            except Exception as _pe:  # 已落盘,发布失败不翻转成败防重试双写
                self.last_publish_error = str(_pe)
                logger.warning(f'策略配置事件发布失败(已落盘): {_pe}')
            logger.info(f"策略配置已删除: {strategy_id}")
            return True
        except Exception as e:
            logger.error(f"删除策略配置失败: {e}")
            return False

    def get_strategy_config(self, strategy_id: str, owner_id: Optional[str] = None) -> Optional[StrategyConfig]:
        """获取策略配置(副本,外部改enabled/parameters不毒化权威状态)"""
        _c = self._config_by_id(strategy_id, owner_id)
        return __import__('copy').deepcopy(_c) if _c is not None else None

    def get_all_strategy_configs(self) -> List[StrategyConfig]:
        """获取所有策略配置(副本)"""
        return __import__('copy').deepcopy(list(self._strategy_configs.values()))


    @staticmethod
    def _prune_tasks(tasks, cap=128):
        """任务表有界(迭代102): 终态任务保留最近cap个,运行中不淘汰。"""
        _term = {'completed', 'failed', 'cancelled'}
        _done = [k for k, t in tasks.items()
                 if str(getattr(getattr(t, 'status', None), 'value',
                                getattr(t, 'status', ''))).lower() in _term]
        for _k in _done[:max(0, len(_done) - cap)]:
            tasks.pop(_k, None)

    def get_all_backtest_tasks(self) -> Dict[str, BacktestTask]:
        """获取所有回测任务(深副本,外部改状态/结果不毒化)"""
        return __import__('copy').deepcopy(self._backtest_tasks)

    def _clone_strategy_config_locked(self, source_strategy_id: str, new_strategy_id: str, owner_id: Optional[str] = None) -> bool:
        """克隆策略配置"""
        try:
            source_config = self._config_by_id(source_strategy_id, owner_id)
            if source_config is None:
                logger.error(f"源策略配置不存在: {source_strategy_id}")
                return False
            _owner = owner_id if owner_id is not None else source_config.metadata.get('owner_id')
            if self._key(_owner, new_strategy_id) in self._strategy_configs:
                logger.error(f"目标策略配置已存在: {new_strategy_id}")
                return False


            new_config = StrategyConfig(
                strategy_id=new_strategy_id,
                plugin_type=source_config.plugin_type,
                parameters=__import__('copy').deepcopy(source_config.parameters),
                metadata=__import__('copy').deepcopy(source_config.metadata),
                enabled=False  # 克隆默认禁用,禁用策略不得克隆复活
            )

            if not self._valid_id(new_strategy_id):
                return False
            if _owner is not None and sum(1 for k in self._strategy_configs if k[0] == _owner) >= 200:
                return False
            if _owner is not None:
                new_config.metadata['owner_id'] = _owner
            else:
                new_config.metadata.pop('owner_id', None)
            if not self._config_within_cap(new_config):
                return False
            _k = self._key(_owner, new_strategy_id)
            self._strategy_configs[_k] = new_config
            if not self._persist_strategy_configs([(_k, new_config)]):
                del self._strategy_configs[_k]
                return False
            logger.info(f"策略配置已克隆: {source_strategy_id} -> {new_strategy_id}")
            return True

        except Exception as e:
            logger.error(f"克隆策略配置失败: {e}")
            return False

    # 回测服务
    async def run_backtest(self,
                           strategy_id: str,
                           market_data: StandardMarketData,
                           context: StrategyContext,
                           mode: TradingMode = TradingMode.BACKTEST) -> str:
        """运行回测"""
        try:
            if mode != TradingMode.BACKTEST:
                # 此前LIVE/PAPER建BACKTEST上下文双轨不一致:诚实拒绝
                raise ValueError(f"run_backtest仅支持BACKTEST模式,收到{mode.value}")
            if self._config_by_id(strategy_id) is None:
                raise ValueError(f"策略配置不存在: {strategy_id}")

            # 动态更新并发限制
            self._update_concurrent_limits()
            
            # 检查并发限制
            current_backtests = len(self._running_backtests)
            if current_backtests >= self._max_concurrent_backtests:
                raise ValueError(f"回测任务数量超限，最大允许 {self._max_concurrent_backtests} 个，当前运行中: {current_backtests} 个。请等待当前任务完成后再提交新任务。")

            # 创建回测任务
            task_id = f"backtest_{strategy_id}_{uuid.uuid4().hex[:8]}"

            backtest_task = BacktestTask(
                task_id=task_id,
                strategy_config=__import__('copy').deepcopy(self._config_by_id(strategy_id)),
                market_data=__import__('copy').deepcopy(market_data),
                context=__import__('copy').deepcopy(context)
            )

            
            self._prune_tasks(self._backtest_tasks)
            self._backtest_tasks[task_id] = backtest_task

            # 创建模式上下文并传递给策略
            mode_context = ModeContext.create_backtest(
                start_date=context.start_date.isoformat() if hasattr(context.start_date, 'isoformat') else str(context.start_date),
                end_date=context.end_date.isoformat() if hasattr(context.end_date, 'isoformat') else str(context.end_date),
                mode=mode.value,
                use_full_data=mode == TradingMode.BACKTEST,
                performance_critical=mode == TradingMode.LIVE,
            )
            
            logger.info(f"创建模式上下文：{mode.value}, 策略：{strategy_id}, 时间范围：{context.start_date} 至 {context.end_date}")

            # 启动回测任务（带超时控制）
            try:
                async_task = asyncio.create_task(
                    asyncio.wait_for(
                        self._execute_backtest(task_id, mode_context),
                        timeout=self._backtest_timeout_seconds
                    )
                )
                self._running_backtests[task_id] = async_task
                def _bt_done(_t, _tid=task_id, _task=backtest_task):
                    self._running_backtests.pop(_tid, None)
                    if _t.cancelled():
                        if _task.status not in (BacktestStatus.COMPLETED, BacktestStatus.FAILED, BacktestStatus.CANCELLED):
                            _task.status = BacktestStatus.CANCELLED
                            _task.completed_at = datetime.now()
                    elif _t.exception() is not None:
                        if _task.status not in (BacktestStatus.COMPLETED, BacktestStatus.FAILED, BacktestStatus.CANCELLED):
                            _task.status = BacktestStatus.FAILED
                            _task.error_message = f"回测超时/异常: {type(_t.exception()).__name__}"
                            _task.completed_at = datetime.now()
                async_task.add_done_callback(_bt_done)
            except asyncio.TimeoutError:
                backtest_task.status = BacktestStatus.FAILED
                backtest_task.error_message = f"回测任务超时，已超过 {self._backtest_timeout_seconds} 秒"
                backtest_task.completed_at = datetime.now()
                logger.error(f"回测任务超时: {task_id}, 超时时间: {self._backtest_timeout_seconds}秒")
                raise ValueError(backtest_task.error_message)

            logger.info(f"回测任务已启动: {task_id}, 策略: {strategy_id}, 市场数据: {market_data.symbol}, 时间范围: {context.start_date} 至 {context.end_date}")
            return task_id

        except Exception as e:
            logger.error(f"启动回测失败: {e}, 策略ID: {strategy_id}, 错误类型: {type(e).__name__}")
            logger.error(f"回测请求上下文: market_data={getattr(market_data,'symbol',None)}, context={getattr(context,'symbol',None)}")
            raise

    async def _execute_backtest(self, task_id: str, mode_context: ModeContext = None) -> None:
        """执行回测"""
        backtest_task = self._backtest_tasks[task_id]
        strategy_id = backtest_task.strategy_config.strategy_id
        plugin_type = backtest_task.strategy_config.plugin_type

        if backtest_task.cancel_requested:
            backtest_task.status = BacktestStatus.CANCELLED
            backtest_task.completed_at = datetime.now()
            return
        try:
            backtest_task.status = BacktestStatus.RUNNING
            backtest_task.started_at = datetime.now()
            logger.info(f"开始执行回测任务: {task_id}, 策略: {strategy_id}, 插件类型: {plugin_type}")
            
            # 发布策略启动事件
            try:
                start_event = StrategyStartedEvent(
                    timestamp=datetime.now(),
                    strategy_id=strategy_id,
                    context=backtest_task.context,
                    parameters=backtest_task.strategy_config.parameters
                )
                publish_strategy_event(start_event)
            except Exception as e:
                logger.warning(f"发布策略启动事件失败: {e}")

            # 创建策略插件实例
            plugin = self.create_strategy_plugin(plugin_type)
            if not plugin:
                error_msg = f"无法创建策略插件: {plugin_type}"
                logger.error(f"回测任务 {task_id} 失败: {error_msg}")
                raise ValueError(error_msg)

            # 设置策略的模式上下文
            if mode_context and hasattr(plugin, 'mode_context'):
                plugin.mode_context = mode_context
                logger.info(f"已为策略 {strategy_id} 设置模式上下文：{mode_context.mode.value}")
            
            # 更新插件使用时间
            self._update_plugin_last_used(plugin)
            # 更新插件状态为RUNNING
            for plugin_id, plugin_info in self._strategy_plugins.items():
                if plugin_info.plugin is plugin:
                    plugin_info.status = PluginStatus.RUNNING
                    backtest_task._plugin_id = plugin_id
                    break
            
            # 补全缺失的必填参数
            strategy_info = plugin.get_strategy_info()
            updated_parameters = dict(backtest_task.strategy_config.parameters)
            
            for param_def in strategy_info.parameters:
                param_name = param_def.name
                if param_def.required and param_name not in updated_parameters:
                    updated_parameters[param_name] = param_def.default_value
                    logger.debug(f"为策略 {strategy_id} 补全必填参数: {param_name} = {param_def.default_value}")
            
            # 初始化策略
            logger.debug(f"初始化策略: {strategy_id}, 参数: {updated_parameters}")
            if not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(plugin.initialize_strategy(backtest_task.context, updated_parameters)):
                error_msg = f"策略初始化失败: {strategy_id}, 插件: {plugin_type}"
                logger.error(f"回测任务 {task_id} 失败: {error_msg}")
                raise ValueError(error_msg)

            # 设置策略的模式上下文
            if mode_context and hasattr(plugin, 'mode_context'):
                plugin.mode_context = mode_context
                logger.info(f"已为策略 {strategy_id} 设置模式上下文：{mode_context.mode.value}")
            
            # 更新插件使用时间
            self._update_plugin_last_used(plugin)
            
            # 执行回测 - 生成信号
            logger.debug(f"生成交易信号: {strategy_id}, 市场数据大小: {len(backtest_task.market_data.datetime)}")
            
            # 获取市场数据的DataFrame格式
            market_data_df = backtest_task.market_data.to_dataframe()
            
            # 设置当前symbol属性，供插件使用
            current_symbol = backtest_task.market_data.symbol
            if hasattr(plugin, '_current_symbol'):
                plugin._current_symbol = current_symbol
            
            signals = self._call_generate_signals(plugin, market_data_df, backtest_task.context)
            backtest_task.progress = 0.5
            logger.debug(f"信号生成完成: {strategy_id}, 信号数量: {len(signals)}")
            
            # 发布信号生成事件
            if signals:
                try:
                    signal_event = SignalGeneratedEvent(
                        timestamp=datetime.now(),
                        strategy_id=strategy_id,
                        signals=signals,
                        symbol=backtest_task.market_data.symbol
                    )
                    publish_strategy_event(signal_event)
                except Exception as e:
                    logger.warning(f"发布信号生成事件失败: {e}")

            # 设置策略的模式上下文
            if mode_context and hasattr(plugin, 'mode_context'):
                plugin.mode_context = mode_context
                logger.info(f"已为策略 {strategy_id} 设置模式上下文：{mode_context.mode.value}")
            
            # 更新插件使用时间
            self._update_plugin_last_used(plugin)
            
            # 模拟交易执行和性能计算
            logger.debug(f"计算策略性能: {strategy_id}")
            performance = self._performance_from_signals(
                backtest_task.market_data, backtest_task.context, signals)
            logger.debug(f"性能计算完成: {strategy_id}, 性能指标: {performance}")
            
            # 更新插件状态为IDLE
            self._update_plugin_last_used(plugin)

            if backtest_task.cancel_requested:
                # 取消已请求: 丢弃结果/缓存, 终态 CANCELLED 不被 COMPLETED 覆盖
                backtest_task.result = None
                backtest_task.status = BacktestStatus.CANCELLED
                backtest_task.completed_at = datetime.now()
                logger.info(f"回测任务已取消(结果丢弃): {task_id}")
                return
            # 保存结果
            backtest_task.result = performance
            backtest_task.progress = 1.0
            backtest_task.status = BacktestStatus.COMPLETED
            backtest_task.completed_at = datetime.now()

            # 计算执行时间
            execution_time = (backtest_task.completed_at - backtest_task.started_at).total_seconds()
            
            # 性能缓存键含task_id永不命中(幽灵缓存)已删除,不再写入

            logger.info(f"回测任务完成: {task_id}, 策略: {strategy_id}, 执行时间: {execution_time:.2f}秒, 信号数量: {len(signals)}")
            
            # 发布策略停止事件（成功完成）
            try:
                stop_event = StrategyStoppedEvent(
                    timestamp=datetime.now(),
                    strategy_id=strategy_id,
                    reason="completed",
                    performance=performance
                )
                publish_strategy_event(stop_event)
            except Exception as e:
                logger.warning(f"发布策略停止事件失败: {e}")

        except asyncio.CancelledError:
            backtest_task.status = BacktestStatus.CANCELLED
            backtest_task.completed_at = datetime.now()
            raise
        except Exception as e:
            if backtest_task.cancel_requested:
                backtest_task.status = BacktestStatus.CANCELLED
                backtest_task.completed_at = datetime.now()
                return
            backtest_task.status = BacktestStatus.FAILED
            backtest_task.error_message = str(e)
            backtest_task.completed_at = datetime.now()
            
            # 记录详细错误信息
            logger.error(f"回测任务失败: {task_id}, 策略: {strategy_id}, 插件: {plugin_type}, 错误类型: {type(e).__name__}, 错误信息: {e}")
            logger.error(f"错误堆栈: {traceback.format_exc()}")
            logger.error(f"回测上下文: {backtest_task.context}")
            
            # 发布策略错误事件
            try:
                error_event = StrategyErrorEvent(
                    timestamp=datetime.now(),
                    strategy_id=strategy_id,
                    error_message=str(e),
                    error=e,
                    stack_trace=traceback.format_exc()
                )
                publish_strategy_event(error_event)
            except Exception as event_error:
                logger.warning(f"发布策略错误事件失败: {event_error}")

        finally:
            _own = self._strategy_plugins.get(getattr(backtest_task, '_plugin_id', None))
            if _own is not None and _own.status == PluginStatus.RUNNING:
                _own.status = PluginStatus.IDLE  # 只复位本任务插件,不串扰并发回测
            if task_id in self._running_backtests:
                del self._running_backtests[task_id]
                logger.debug(f"清理运行中的回测任务: {task_id}")

    def _performance_from_signals(self, market_data, context, signals):
        """R6: real performance by feeding plugin signals to the unified
        engine. Plugin calculate_performance stubs return all-zero and
        the old equity curve was a linear interpolation of total return
        (drawdown ~= 0) -- fabricated. Returns PerformanceMetrics or
        raises; callers must not fall back to stub zeros."""
        from backtest.unified_backtest_engine import UnifiedBacktestEngine
        df = market_data.to_dataframe().copy()
        if 'code' not in df.columns:
            df['code'] = market_data.symbol
        sig = pd.Series(0.0, index=df.index, dtype=float)
        if df.index.duplicated().any():
            raise RuntimeError('市场数据时间戳重复,绩效不可用不覆盖')
        if isinstance(signals, (pd.Series, pd.DataFrame)):
            _raw = signals if isinstance(signals, pd.Series) else signals.get('signal')
            if _raw is None:
                raise RuntimeError('信号DataFrame缺signal列,绩效不可用')
            if _raw.index.duplicated().any():
                raise RuntimeError('信号时间戳重复,绩效不可用不覆盖')
            # bool信号不得to_numeric成1.0冒充买入
            if str(_raw.dtype) == 'bool' or _raw.map(lambda v: isinstance(v, bool)).any():
                raise RuntimeError('信号含bool,绩效不可用')
            _vals = pd.to_numeric(_raw, errors='coerce')
            if _vals.isna().any() or not _vals.map(lambda x: x == x and abs(x) != float('inf')).all():
                raise RuntimeError('信号含NaN/Inf,故障不得填0冒充无交易')
            _overlap = _raw.index.intersection(df.index)
            if len(df) and len(_overlap) / len(df) < 0.5:
                raise RuntimeError(f'信号索引覆盖不足 {len(_overlap)}/{len(df)},错位不得填0')
            _coverage = (len(_overlap) / len(df)) if len(df) else 0.0
            sig = _vals.reindex(df.index).fillna(0.0).astype(float)
        else:
            _items = list(signals or [])
            _dropped = 0
            _seen_ts = set()
            for item in _items:
                ts = item.get('timestamp') if isinstance(item, dict) else getattr(item, 'timestamp', None)
                st = item.get('signal_type') if isinstance(item, dict) else getattr(item, 'signal_type', None)
                if ts is None or ts not in sig.index:
                    _dropped += 1
                    continue
                if ts in _seen_ts:
                    raise RuntimeError(f'列表信号时间戳重复拒绝覆盖: {ts!r}')
                _seen_ts.add(ts)
                # 精确方向匹配:buyback等子串/未知/bool计dropped降级,不当buy
                if isinstance(st, bool):
                    _dropped += 1; continue
                if isinstance(st, (int, float)):
                    if st == 1: sig.loc[ts] = 1.0
                    elif st == -1: sig.loc[ts] = -1.0
                    elif st == 0: sig.loc[ts] = 0.0
                    else: _dropped += 1
                    continue
                name = str(getattr(st, 'name', getattr(st, 'value', st))).strip().lower()
                if name in ('buy', 'strong_buy', 'long', '1', '1.0'):
                    sig.loc[ts] = 1.0
                elif name in ('sell', 'strong_sell', 'short', '-1', '-1.0'):
                    sig.loc[ts] = -1.0
                elif name in ('hold', 'neutral', 'flat', '0', '0.0'):
                    sig.loc[ts] = 0.0
                else:
                    _dropped += 1
            if _items and _dropped / len(_items) > 0.5:
                raise RuntimeError(f'列表信号时间戳丢弃 {_dropped}/{len(_items)},错位不得填0')
            _coverage = (1.0 - _dropped / len(_items)) if _items else 1.0
        df['signal'] = sig.values
        # initial_capital=0/None/bool/NaN不得变100000冒充;缺属性才用默认
        _cap_raw = getattr(context, 'initial_capital', 100000)
        if isinstance(_cap_raw, bool) or not isinstance(_cap_raw, (int, float)) \
                or _cap_raw != _cap_raw or abs(_cap_raw) == float('inf') or _cap_raw <= 0:
            raise RuntimeError(f'initial_capital非法拒绝编造100000: {_cap_raw!r}')
        capital = float(_cap_raw)
        result = UnifiedBacktestEngine(
            use_vectorized_engine=True, auto_select_engine=True).run_backtest(
            data=df, signal_col='signal', price_col='close',
            initial_capital=capital)
        if not isinstance(result, dict) or result.get('equity_curve') is None:
            raise RuntimeError('统一引擎未返回净值曲线，绩效不可用')
        equity = pd.Series(result['equity_curve']).astype(float)
        if len(equity) == 0:
            raise RuntimeError('统一引擎净值曲线为空，绩效不可用')
        if not equity.map(lambda x: x == x and abs(x) != float('inf')).all() or not (capital == capital and abs(capital) != float('inf')) or capital <= 0:
            raise RuntimeError('净值/初始资金含NaN/Inf,绩效不可用不落COMPLETED')
        drawdown = equity / equity.cummax() - 1.0
        trades = result.get('trades') or []
        if not isinstance(trades, (list, tuple)):
            raise RuntimeError('引擎trades非list,绩效不可用')
        pnls = []
        for t in trades:
            v = t.get('pnl', t.get('profit')) if isinstance(t, dict) else getattr(t, 'pnl', None)
            if v is not None:
                # bool/NaN/Inf/字符串pnl不得直入胜率/盈亏比
                if isinstance(v, bool) or not isinstance(v, (int, float)) \
                        or v != v or abs(v) == float('inf'):
                    raise RuntimeError(f'trade pnl非法拒绝入绩效: {v!r}')
                pnls.append(float(v))
        # 引擎指标有限门:NaN/Inf/bool不得直入PerformanceMetrics;
        # 非有限置None未评估+degraded(全胜profit_factor=inf不误杀整场)
        _metric_bad = []
        _clean_metric = {}
        for _mk in ('annualized_return', 'sharpe_ratio', 'win_rate', 'profit_factor'):
            _mv = result.get(_mk)
            if _mv is None:
                _clean_metric[_mk] = None
            elif isinstance(_mv, bool) or not isinstance(_mv, (int, float)) \
                    or _mv != _mv or abs(_mv) == float('inf'):
                _clean_metric[_mk] = None; _metric_bad.append(_mk)
            else:
                _clean_metric[_mk] = float(_mv)
        _tt = result.get('total_trades', len(trades))
        if isinstance(_tt, bool) or not isinstance(_tt, int) or _tt < 0:
            raise RuntimeError(f'引擎total_trades非法: {_tt!r}')
        wins = [x for x in pnls if x > 0]; losses = [x for x in pnls if x < 0]
        gross_win = sum(wins); gross_loss = abs(sum(losses))
        dates = list(df.index)
        return PerformanceMetrics(
            total_return=float(equity.iloc[-1] / capital - 1.0),
            annual_return=_clean_metric['annualized_return'],
            sharpe_ratio=_clean_metric['sharpe_ratio'],
            max_drawdown=float(abs(drawdown.min())),
            win_rate=(float(len(wins) / len(pnls)) if pnls else _clean_metric['win_rate']),
            profit_factor=(float(gross_win / gross_loss) if gross_loss > 0 else _clean_metric['profit_factor']),
            total_trades=int(_tt),
            winning_trades=len(wins), losing_trades=len(losses),
            avg_win=float(gross_win / len(wins)) if wins else 0.0,
            avg_loss=float(sum(losses) / len(losses)) if losses else 0.0,
            start_date=dates[0] if dates else context.start_date,
            end_date=dates[-1] if dates else context.end_date,
            equity_curve=equity, drawdown_curve=drawdown,
            metadata={'source': 'unified_engine_signals',
                      'signal_coverage': _coverage,
                      'degraded': _coverage < 1.0 or bool(_metric_bad),
                      'nonfinite_metrics': _metric_bad,
                      'warnings': list(result.get('warnings', []) or []) + (
                          [f'信号覆盖率{_coverage:.1%},缺口段按HOLD填充,绩效降级']
                          if _coverage < 1.0 else [])})

    def _calculate_equity_curves(self, market_data: StandardMarketData,
                                  context: StrategyContext,
                                  performance: PerformanceMetrics) -> Tuple[Optional[pd.Series], Optional[pd.Series]]:
        """Return the real curves attached by _performance_from_signals.

        R6: the previous implementation linearly interpolated total
        return across bars (drawdown ~= 0) -- fabricated. Without a
        real equity curve there is nothing honest to return."""
        equity = getattr(performance, 'equity_curve', None)
        if equity is None or len(equity) == 0:
            return None, None
        return equity, self._calculate_drawdown_curve(equity)

    def _calculate_drawdown_curve(self, equity_curve: pd.Series) -> pd.Series:
        """计算回撤曲线"""
        try:
            if equity_curve is None or len(equity_curve) == 0:
                return pd.Series()
            
            cumulative_max = equity_curve.cummax()
            
            if len(cumulative_max) == 0:
                return pd.Series()
            
            abs_cumulative_max = cumulative_max.abs()
            
            min_value = abs_cumulative_max.abs().min()
            if pd.isna(min_value) or min_value == 0:
                abs_cumulative_max = abs_cumulative_max.replace(0, 1.0)
            
            drawdown = (equity_curve - cumulative_max) / abs_cumulative_max
            
            all_na = drawdown.isna().all()
            if all_na:
                return pd.Series()
            
            return drawdown
            
        except Exception as e:
            logger.error(f"计算回撤曲线失败: {e}")
            return pd.Series()

    def get_backtest_status(self, task_id: str) -> Optional[Dict[str, Any]]:
        """获取回测状态"""
        if task_id not in self._backtest_tasks:
            return None

        task = self._backtest_tasks[task_id]
        return {
            'task_id': task_id,
            'status': task.status.value,
            'progress': task.progress,
            'created_at': task.created_at,
            'started_at': task.started_at,
            'completed_at': task.completed_at,
            'error_message': task.error_message
        }

    def get_backtest_result(self, task_id: str) -> Optional[PerformanceMetrics]:
        """获取回测结果"""
        if task_id not in self._backtest_tasks:
            return None

        task = self._backtest_tasks[task_id]
        return __import__('copy').deepcopy(task.result)

    def cancel_backtest(self, task_id: str) -> bool:
        """取消回测. Unknown or already-terminal task -> False
        (old code returned True for any id: fake cancel success)."""
        try:
            _task = self._backtest_tasks.get(task_id)
            if _task is None and task_id not in self._running_backtests:
                logger.warning(f"取消回测: 任务不存在 {task_id}")
                return False
            if _task is not None and _task.status in (
                    BacktestStatus.COMPLETED, BacktestStatus.FAILED,
                    BacktestStatus.CANCELLED):
                logger.warning(f"取消回测: 任务已终态 {_task.status}")
                return False
            if _task is not None:
                _task.cancel_requested = True
            if task_id in self._running_backtests:
                # 运行中只请求取消: 状态 CANCELLING, 执行体确认后才落 CANCELLED
                if _task is not None:
                    _task.status = BacktestStatus.CANCELLING
                self._running_backtests[task_id].cancel()
                logger.info(f"回测取消已请求(运行中): {task_id}")
                return True
            if _task is not None:
                _task.status = BacktestStatus.CANCELLED
                _task.completed_at = datetime.now()
            logger.info(f"回测任务已取消: {task_id}")
            return True

        except Exception as e:
            logger.error(f"取消回测任务失败: {e}")
            return False

    def get_batch_backtest_status(self, task_ids: List[str]) -> List[Dict[str, Any]]:
        """获取批量回测状态"""
        try:
            status_list = []
            for task_id in task_ids:
                if task_id in self._backtest_tasks:
                    task = self._backtest_tasks[task_id]
                    status_list.append({
                        'task_id': task_id,
                        'status': task.status.value,
                        'progress': task.progress,
                        'error_message': task.error_message
                    })
                else:
                    status_list.append({
                        'task_id': task_id,
                        'status': 'not_found',
                        'progress': 0,
                        'error_message': '任务不存在'
                    })
            return status_list
        except Exception as e:
            logger.error(f"获取批量回测状态失败: {e}")
            self.last_query_error=str(e)
            return [{'task_id':tid,'status':'error','progress':None,'error_message':str(e),'assessed':False} for tid in task_ids]

    def cancel_batch_backtest(self, task_ids: List[str]) -> bool:
        """取消批量回测"""
        if not task_ids: return False
        try:
            success_count = 0
            for task_id in task_ids:
                if self.cancel_backtest(task_id):
                    success_count += 1
            logger.info(f"批量取消回测任务: {success_count}/{len(task_ids)} 成功")
            return success_count == len(task_ids)
        except Exception as e:
            logger.error(f"批量取消回测任务失败: {e}")
            return False

    # 优化服务
    async def run_optimization(self,
                               strategy_id: str,
                               optimization_params: Dict[str, Any],
                               market_data: StandardMarketData,
                               context: StrategyContext) -> str:
        """运行策略优化"""
        try:
            if self._config_by_id(strategy_id) is None:
                raise ValueError(f"策略配置不存在: {strategy_id}")

            # 动态更新并发限制
            self._update_concurrent_limits()
            
            # 检查并发限制
            current_optimizations = len(self._running_optimizations)
            if current_optimizations >= self._max_concurrent_optimizations:
                raise ValueError(f"优化任务数量超限，最大允许 {self._max_concurrent_optimizations} 个，当前运行中: {current_optimizations} 个。优化任务资源消耗较大，请等待当前任务完成后再提交新任务。")

            # 创建优化任务
            task_id = f"optimization_{strategy_id}_{uuid.uuid4().hex[:8]}"

            optimization_task = OptimizationTask(
                task_id=task_id,
                strategy_config=__import__('copy').deepcopy(self._config_by_id(strategy_id)),
                optimization_params=__import__('copy').deepcopy(optimization_params),
                market_data=__import__('copy').deepcopy(market_data),
                context=__import__('copy').deepcopy(context)
            )

            self._prune_tasks(self._optimization_tasks)
            self._optimization_tasks[task_id] = optimization_task

            # 启动优化任务（带超时控制）
            try:
                async_task = asyncio.create_task(
                    asyncio.wait_for(
                        self._execute_optimization(task_id),
                        timeout=self._optimization_timeout_seconds
                    )
                )
                self._running_optimizations[task_id] = async_task
                def _opt_done(_t, _tid=task_id, _task=optimization_task):
                    self._running_optimizations.pop(_tid, None)
                    if _t.cancelled():
                        if _task.status not in (OptimizationStatus.COMPLETED, OptimizationStatus.FAILED, OptimizationStatus.CANCELLED):
                            _task.status = OptimizationStatus.CANCELLED
                            _task.completed_at = datetime.now()
                    elif _t.exception() is not None:
                        if _task.status not in (OptimizationStatus.COMPLETED, OptimizationStatus.FAILED, OptimizationStatus.CANCELLED):
                            _task.status = OptimizationStatus.FAILED
                            _task.error_message = f"优化超时/异常: {type(_t.exception()).__name__}"
                            _task.completed_at = datetime.now()
                async_task.add_done_callback(_opt_done)
            except asyncio.TimeoutError:
                optimization_task.status = OptimizationStatus.FAILED
                optimization_task.error_message = f"优化任务超时，已超过 {self._optimization_timeout_seconds} 秒"
                optimization_task.completed_at = datetime.now()
                logger.error(f"优化任务超时: {task_id}, 超时时间: {self._optimization_timeout_seconds}秒")
                raise ValueError(optimization_task.error_message)

            logger.info(f"优化任务已启动: {task_id}")
            return task_id

        except Exception as e:
            logger.error(f"启动优化失败: {e}")
            raise

    async def _execute_optimization(self, task_id: str) -> None:
        """执行优化"""
        optimization_task = self._optimization_tasks[task_id]
        strategy_id = optimization_task.strategy_config.strategy_id

        if optimization_task.cancel_requested:
            optimization_task.status = OptimizationStatus.CANCELLED
            optimization_task.completed_at = datetime.now()
            return
        try:
            optimization_task.status = OptimizationStatus.RUNNING
            optimization_task.started_at = datetime.now()

            # 发布优化启动事件
            try:
                start_event = StrategyStartedEvent(
                    timestamp=datetime.now(),
                    strategy_id=strategy_id,
                    context=optimization_task.context,
                    parameters=optimization_task.optimization_params
                )
                publish_strategy_event(start_event)
            except Exception as e:
                logger.warning(f"发布优化启动事件失败: {e}")

            # 获取优化参数
            opt_params = optimization_task.optimization_params
            algorithm = opt_params.get('algorithm', 'grid_search')
            target_metric = opt_params.get('target_metric', 'total_return')
            param_ranges = opt_params.get('parameter_ranges') or opt_params.get('param_ranges') or {}
            if isinstance(param_ranges, list):  # GUI 传 [{name,min,max,step,type}]
                param_ranges = {r['name']: r for r in param_ranges if isinstance(r, dict) and r.get('name')}

            # 执行优化算法
            if algorithm == 'grid_search':
                await self._grid_search_optimization(optimization_task, param_ranges, target_metric)
            elif algorithm == 'random_search':
                await self._random_search_optimization(optimization_task, param_ranges, target_metric)
            elif algorithm == 'bayesian':
                await self._bayesian_optimization(optimization_task, param_ranges, target_metric)
            else:
                raise ValueError(f"不支持的优化算法: {algorithm}")

            if optimization_task.cancel_requested:
                optimization_task.best_parameters = None
                optimization_task.best_performance = None
                optimization_task.status = OptimizationStatus.CANCELLED
                optimization_task.completed_at = datetime.now()
                logger.info(f"优化任务已取消(结果丢弃): {task_id}")
                return
            if not optimization_task.best_parameters:
                optimization_task.status = OptimizationStatus.FAILED
                optimization_task.error_message = '优化全部迭代失败, 无最佳参数'
                optimization_task.completed_at = datetime.now()
                logger.error(f"优化任务失败(全迭代无结果): {task_id}")
                return
            optimization_task.status = OptimizationStatus.COMPLETED
            optimization_task.completed_at = datetime.now()

            logger.info(f"优化任务完成: {task_id}")
            
            # 发布优化停止事件
            try:
                stop_event = StrategyStoppedEvent(
                    timestamp=datetime.now(),
                    strategy_id=strategy_id,
                    reason="optimization_completed",
                    performance=optimization_task.best_performance
                )
                publish_strategy_event(stop_event)
            except Exception as e:
                logger.warning(f"发布优化停止事件失败: {e}")

        except asyncio.CancelledError:
            optimization_task.status = OptimizationStatus.CANCELLED
            optimization_task.completed_at = datetime.now()
            raise
        except Exception as e:
            if optimization_task.cancel_requested:
                optimization_task.status = OptimizationStatus.CANCELLED
                optimization_task.completed_at = datetime.now()
                return
            optimization_task.status = OptimizationStatus.FAILED
            optimization_task.error_message = str(e)
            optimization_task.completed_at = datetime.now()

            logger.error(f"优化任务失败: {task_id}, 错误: {e}")
            
            # 发布优化错误事件
            try:
                error_event = StrategyErrorEvent(
                    timestamp=datetime.now(),
                    strategy_id=strategy_id,
                    error_message=str(e),
                    error=e,
                    stack_trace=traceback.format_exc()
                )
                publish_strategy_event(error_event)
            except Exception as event_error:
                logger.warning(f"发布优化错误事件失败: {event_error}")

        finally:
            # 清理运行中的任务
            if task_id in self._running_optimizations:
                del self._running_optimizations[task_id]

    async def _grid_search_optimization(self,
                                        optimization_task: OptimizationTask,
                                        param_ranges: Dict[str, Any],
                                        target_metric: str) -> None:
        """网格搜索优化"""
        # 生成参数组合
        _mi = optimization_task.optimization_params.get('max_iterations', 1000)
        if isinstance(_mi,bool) or not isinstance(_mi,int) or not 1<=_mi<=10000:
            raise ValueError('max_iterations须1..10000整数')
        param_combinations = self._generate_parameter_combinations(param_ranges, _mi)
        total_combinations = len(param_combinations)

        best_score = float('-inf')
        best_params = None
        best_performance = None

        for i, params in enumerate(param_combinations):
            try:
                # 更新策略参数
                test_params = optimization_task.strategy_config.parameters.copy()
                test_params.update(params)

                # 运行回测
                plugin = self.create_strategy_plugin(optimization_task.strategy_config.plugin_type)
                if plugin and __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(plugin.initialize_strategy(optimization_task.context, test_params)):
                    market_data_df = optimization_task.market_data.to_dataframe()
                    
                    # 设置当前symbol属性，供插件使用
                    if hasattr(plugin, '_current_symbol'):
                        plugin._current_symbol = optimization_task.market_data.symbol
                    
                    signals = self._call_generate_signals(plugin, market_data_df, optimization_task.context)
                    performance = self._performance_from_signals(
                        optimization_task.market_data, optimization_task.context, signals)

                    # 评估性能
                    score = self._evaluate_performance(performance, target_metric)

                    # 记录历史
                    optimization_task.optimization_history.append({
                        'iteration': i + 1,
                        'parameters': params.copy(),
                        'performance': performance,
                        'score': score,
                        'status': 'evaluated' if score is not None else 'unevaluated',
                    })

                    # 更新最佳结果(未评估不参与选优, 缺失不得以0胜全负)
                    if score is not None and score > best_score:
                        best_score = score
                        best_params = params.copy()
                        best_performance = performance
                else:
                    logger.warning(f"参数组合 {params} 初始化失败")

                # 更新进度
                optimization_task.progress = (i + 1) / total_combinations

                # 避免CPU占用过高
                if i % 10 == 0:
                    await asyncio.sleep(0.01)

            except Exception as e:
                logger.warning(f"优化迭代失败: {e}")
            finally:
                self._release_strategy_plugin(locals().get('plugin'))
                plugin = None

        # 保存最佳结果
        optimization_task.best_parameters = best_params
        optimization_task.best_performance = best_performance

    async def _random_search_optimization(self,
                                          optimization_task: OptimizationTask,
                                          param_ranges: Dict[str, Any],
                                          target_metric: str) -> None:
        """随机搜索优化"""
        max_iterations = optimization_task.optimization_params.get('max_iterations', 100)
        if isinstance(max_iterations,bool) or not isinstance(max_iterations,int) or not 1<=max_iterations<=10000:
            raise ValueError('max_iterations须1..10000整数')

        best_score = float('-inf')
        best_params = None
        best_performance = None

        for i in range(max_iterations):
            try:
                # 随机生成参数
                params = self._generate_random_parameters(param_ranges)

                # 更新策略参数
                test_params = optimization_task.strategy_config.parameters.copy()
                test_params.update(params)

                # 运行回测
                plugin = self.create_strategy_plugin(optimization_task.strategy_config.plugin_type)
                if plugin and __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(plugin.initialize_strategy(optimization_task.context, test_params)):
                    market_data_df = optimization_task.market_data.to_dataframe()
                    
                    # 设置当前symbol属性，供插件使用
                    if hasattr(plugin, '_current_symbol'):
                        plugin._current_symbol = optimization_task.market_data.symbol
                    
                    signals = self._call_generate_signals(plugin, market_data_df, optimization_task.context)
                    performance = self._performance_from_signals(
                        optimization_task.market_data, optimization_task.context, signals)

                    # 评估性能
                    score = self._evaluate_performance(performance, target_metric)

                    # 记录历史
                    optimization_task.optimization_history.append({
                        'iteration': i + 1,
                        'parameters': params.copy(),
                        'performance': performance,
                        'score': score,
                        'status': 'evaluated' if score is not None else 'unevaluated',
                    })

                    # 更新最佳结果(未评估不参与选优, 缺失不得以0胜全负)
                    if score is not None and score > best_score:
                        best_score = score
                        best_params = params.copy()
                        best_performance = performance
                else:
                    logger.warning(f"参数组合 {params} 初始化失败")

                # 更新进度
                optimization_task.progress = (i + 1) / max_iterations

                # 避免CPU占用过高
                if i % 10 == 0:
                    await asyncio.sleep(0.01)

            except Exception as e:
                logger.warning(f"优化迭代失败: {e}")
            finally:
                self._release_strategy_plugin(locals().get('plugin'))
                plugin = None

        # 保存最佳结果
        optimization_task.best_parameters = best_params
        optimization_task.best_performance = best_performance

    async def _bayesian_optimization(self,
                                     optimization_task: OptimizationTask,
                                     param_ranges: Dict[str, Any],
                                     target_metric: str) -> None:
        """贝叶斯优化（基于统一 BayesianOptimizer 模块：GP+EI+手动GP降级+最近邻降级）"""
        from core.optimization import BayesianOptimizer, ParameterSpec, OptParameterType, AcquisitionFunction

        max_iterations = optimization_task.optimization_params.get('max_iterations', 50)
        if isinstance(max_iterations,bool) or not isinstance(max_iterations,int) or not 1<=max_iterations<=10000:
            raise ValueError('max_iterations须1..10000整数')

        specs = []
        for key in sorted(param_ranges.keys()):
            pr = param_ranges[key]
            if isinstance(pr, dict):
                lo = pr.get('min', 0)
                hi = pr.get('max', 1)
                if isinstance(lo, int) and isinstance(hi, int):
                    specs.append(ParameterSpec(key, OptParameterType.DISCRETE,
                                 bounds=(int(lo), int(hi))))
                else:
                    specs.append(ParameterSpec(key, OptParameterType.CONTINUOUS,
                                 bounds=(float(lo), float(hi))))
            elif isinstance(pr, list) and len(pr) > 0:
                specs.append(ParameterSpec(key, OptParameterType.ORDINAL, values=pr))
            else:
                specs.append(ParameterSpec(key, OptParameterType.CONTINUOUS, bounds=(0.0, 1.0)))

        if not specs:
            optimization_task.best_parameters = None  # 空规格未评估,上层判FAILED不报COMPLETED
            optimization_task.best_performance = None
            return

        iteration = [0]

        def wrapped_objective(**kwargs):
            iteration[0] += 1
            test_params = optimization_task.strategy_config.parameters.copy()
            test_params.update(kwargs)

            plugin = self.create_strategy_plugin(optimization_task.strategy_config.plugin_type)
            if plugin and __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(plugin.initialize_strategy(optimization_task.context, test_params)):
                if hasattr(plugin, '_current_symbol'):
                    plugin._current_symbol = optimization_task.market_data.symbol
                market_data_df = optimization_task.market_data.to_dataframe()
                try:
                    _sigs = self._call_generate_signals(plugin, market_data_df, optimization_task.context)
                except RuntimeError as _sig_err:
                    optimization_task.optimization_history.append({
                        'iteration': iteration[0], 'parameters': kwargs.copy(),
                        'performance': None, 'score': None,
                        'status': 'unevaluated', 'error': str(_sig_err)})
                    self._release_strategy_plugin(plugin)
                    return float('-inf')
                performance = self._performance_from_signals(
                    optimization_task.market_data, optimization_task.context, _sigs)
                score = self._evaluate_performance(performance, target_metric)

                optimization_task.optimization_history.append({
                    'iteration': iteration[0],
                    'parameters': kwargs.copy(),
                    'performance': performance,
                    'score': score,
                    'status': 'evaluated' if score is not None else 'unevaluated',
                })
                optimization_task.progress = iteration[0] / max_iterations
                # 未评估给GP最差惩罚, 不当真实0分学习
                self._release_strategy_plugin(plugin)
                return score if score is not None else float('-inf')

            self._release_strategy_plugin(plugin)
            return float('-inf')

        n_init = max(5, max_iterations // 5)

        optimizer = BayesianOptimizer(
            specs,
            acquisition=AcquisitionFunction.EI,
            random_state=42,
        )

        result = optimizer.optimize(
            wrapped_objective,
            n_calls=max_iterations,
            n_initial_points=n_init,
            n_candidates_per_iter=500,
            maximize=True,
        )

        _evaluated = [x for x in optimization_task.optimization_history
                      if x.get('score') is not None]
        best_entry = max(_evaluated, key=lambda x: x['score'], default=None)
        if best_entry:
            optimization_task.best_parameters = best_entry['parameters']
            optimization_task.best_performance = best_entry['performance']
            optimization_task.progress = 1.0

    def _normalize_params(self, params: Dict[str, Any], param_ranges: Dict[str, Any]) -> np.ndarray:
        """将参数字典归一化为 [0, 1] 区间向量"""
        vec = []
        for key in sorted(param_ranges.keys()):
            pr = param_ranges[key]
            val = params.get(key, 0)
            if isinstance(pr, dict):
                lo = pr.get('min', 0)
                hi = pr.get('max', 1)
                if hi != lo:
                    vec.append((float(val) - lo) / (hi - lo))
                else:
                    vec.append(0.5)
            elif isinstance(pr, list) and len(pr) > 0:
                try:
                    idx = pr.index(val)
                except ValueError:
                    idx = 0
                vec.append(idx / max(len(pr) - 1, 1))
            else:
                vec.append(0.5)
        return np.array(vec, dtype=float)

    def _denormalize_params(self, vec: np.ndarray, param_ranges: Dict[str, Any]) -> Dict[str, Any]:
        """将归一化向量反解为参数字典"""
        params = {}
        sorted_keys = sorted(param_ranges.keys())
        for idx, key in enumerate(sorted_keys):
            pr = param_ranges[key]
            import math as _math
            _raw = float(vec[idx])
            if not _math.isfinite(_raw):
                raise ValueError(f"GP参数向量非有限拒绝钳成上界: {key}={_raw!r}")
            v = max(0.0, min(1.0, _raw))
            if isinstance(pr, dict):
                lo = pr.get('min', 0)
                hi = pr.get('max', 1)
                if isinstance(lo, int) and isinstance(hi, int):
                    discrete_val = int(round(lo + v * (hi - lo)))
                    params[key] = max(lo, min(hi, discrete_val))
                else:
                    continuous_val = lo + v * (hi - lo)
                    params[key] = max(lo, min(hi, continuous_val))
            elif isinstance(pr, list) and len(pr) > 0:
                idx_list = int(round(v * (len(pr) - 1)))
                idx_list = max(0, min(len(pr) - 1, idx_list))
                params[key] = pr[idx_list]
        return params

    def _renormalize_discrete_params(self, params: Dict[str, Any], param_ranges: Dict[str, Any]) -> np.ndarray:
        """将离散化后的参数字典重新归一化为 [0, 1] 向量

        GP 代理模型在连续归一化空间中预测，但整数参数经过 int(round(...)) 离散化后，
        实际评估点与 GP 认为的连续点之间存在偏差。
        本方法将实际评估的离散参数重新归一化，消除 GP 训练数据与真实评估点的不一致。

        Args:
            params: 经 _denormalize_params 离散化后的参数
            param_ranges: 参数范围定义

        Returns:
            与离散参数严格对应的归一化向量
        """
        return self._normalize_params(params, param_ranges)

    def _adjust_for_discretization(
        self,
        candidate_norm: np.ndarray,
        discrete_params: Dict[str, Any],
        evaluated_norm: np.ndarray,
        param_ranges: Dict[str, Any],
        optimization_history: List[Dict[str, Any]],
        pull_strength: float = 0.15
    ) -> np.ndarray:
        """将 GP 预测值向最近的成功评估点微调，减少离散化误差

        当整数参数因 int(round(...)) 发生离散化时，GP 代理模型曲面与真实评估曲面
        之间存在系统性偏差。本方法将归一化向量向已评估的最优点方向微调，
        使后续 GP 探索更贴近真实高分区。

        Args:
            candidate_norm: GP+EI 选出的候选归一化向量
            discrete_params: 候选向量经 _denormalize_params 离散化后的参数
            evaluated_norm: 离散参数重新归一化后的向量
            param_ranges: 参数范围定义
            optimization_history: 历史评估记录
            pull_strength: 微调强度，默认 0.15

        Returns:
            微调后的归一化向量，用于下一次 GP 训练
        """
        sorted_keys = sorted(param_ranges.keys())
        adjusted = evaluated_norm.copy()

        if len(optimization_history) < 3:
            return adjusted

        best_history_entry = max(optimization_history, key=lambda x: x.get('score', float('-inf')), default=None)
        if best_history_entry is None:
            return adjusted

        best_params = best_history_entry.get('parameters', {})
        best_norm = self._normalize_params(best_params, param_ranges)

        for idx, key in enumerate(sorted_keys):
            pr = param_ranges[key]
            if isinstance(pr, dict):
                lo = pr.get('min', 0)
                hi = pr.get('max', 1)
                if isinstance(lo, int) and isinstance(hi, int):
                    continuous_val = candidate_norm[idx]
                    discrete_val_norm = evaluated_norm[idx]
                    best_val_norm = best_norm[idx]

                    pull = pull_strength * (best_val_norm - discrete_val_norm)
                    adjusted[idx] = np.clip(discrete_val_norm + pull, 0.0, 1.0)

        return adjusted

    def _generate_parameter_combinations(self, param_ranges: Dict[str, Any], max_combinations: int = 1000) -> List[Dict[str, Any]]:
        """生成参数组合: 先算术计数封顶, 禁全物化后才发现超限 (迭代112)"""
        import itertools, math
        if isinstance(max_combinations,bool) or not isinstance(max_combinations,int) or not 1<=max_combinations<=100000:
            raise ValueError('max_combinations无效')
        if not isinstance(param_ranges, dict) or len(param_ranges)>32:
            raise ValueError('参数维度过多或类型无效')
        param_values = {}
        total = 1
        for param_name, param_range in param_ranges.items():
            if isinstance(param_range, dict):
                min_val = param_range.get('min', 1); max_val = param_range.get('max', 10); step = param_range.get('step', 1)
                for _v in (min_val, max_val, step):
                    if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not math.isfinite(float(_v)):
                        raise ValueError(f'参数{param_name}范围须有限数值')
                if step <= 0 or max_val < min_val:
                    raise ValueError(f'参数{param_name}步长须正且max>=min')
                count = int(math.floor((float(max_val)-float(min_val))/float(step) + 1e-9)) + 1
                if count > max_combinations:
                    raise ValueError(f'参数{param_name}单维取值{count}超上限{max_combinations}')
                if isinstance(min_val, float) or isinstance(max_val, float) or isinstance(step, float):
                    param_values[param_name] = [min_val + i*step for i in range(count)]
                else:
                    param_values[param_name] = list(range(min_val, max_val + 1, step))
            elif isinstance(param_range, list):
                if not param_range or len(param_range) > max_combinations:
                    raise ValueError(f'参数{param_name}候选为空或超上限')
                param_values[param_name] = list(param_range)
            else:
                raise ValueError(f'参数{param_name}范围类型无效')
            total *= len(param_values[param_name])
            if total > max_combinations:
                raise ValueError(f'参数组合总数超max_iterations上限{max_combinations},拒绝全物化')
        keys = list(param_values.keys()); values = list(param_values.values())
        return [dict(zip(keys, c)) for c in itertools.product(*values)] if keys else [{}]

    def _generate_random_parameters(self, param_ranges: Dict[str, Any]) -> Dict[str, Any]:
        """生成随机参数(校验同组合生成器,step网格采样,未知类型报错不静默丢)"""
        import random, math
        if not isinstance(param_ranges, dict) or len(param_ranges) > 32:
            raise ValueError('参数维度过多或类型无效')
        params = {}
        for param_name, param_range in param_ranges.items():
            if isinstance(param_range, dict):
                min_val = param_range.get('min', 1); max_val = param_range.get('max', 10); step = param_range.get('step', 1)
                for _v in (min_val, max_val, step):
                    if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not math.isfinite(float(_v)):
                        raise ValueError(f'参数{param_name}范围须有限数值')
                if step <= 0 or max_val < min_val:
                    raise ValueError(f'参数{param_name}步长须正且max>=min')
                _count = int(math.floor((float(max_val)-float(min_val))/float(step) + 1e-9)) + 1
                _i = random.randrange(_count)
                _val = min_val + _i * step
                params[param_name] = int(_val) if isinstance(min_val,int) and isinstance(max_val,int) and isinstance(step,int) else float(_val)
            elif isinstance(param_range, list):
                if not param_range:
                    raise ValueError(f'参数{param_name}候选为空')
                params[param_name] = random.choice(param_range)
            else:
                raise ValueError(f'参数{param_name}范围类型无效')
        return params

    def _evaluate_performance(self, performance: PerformanceMetrics, target_metric: str) -> Optional[float]:
        """评估性能指标; 缺失/非有限返 None(未评估), 不填0冒充满分参与选优"""
        def _safe_float(value):
            if value is None:
                return None
            if hasattr(value, 'iloc'):
                try:
                    if len(value) == 0:
                        return None
                    value = value.iloc[0]
                except (TypeError, ValueError, IndexError):
                    return None
            try:
                v = float(value)
            except (TypeError, ValueError):
                return None
            return v if np.isfinite(v) else None
        metrics = {
            'total_return': performance.total_return,
            'sharpe_ratio': performance.sharpe_ratio,
            'win_rate': performance.win_rate,
            'profit_factor': performance.profit_factor,
        }
        if target_metric == 'max_drawdown':
            v = _safe_float(performance.max_drawdown)
            return -v if v is not None else None
        if target_metric not in metrics:
            raise ValueError(f"未知优化目标指标: {target_metric}")
        return _safe_float(metrics[target_metric])

    def get_optimization_status(self, task_id: str) -> Optional[Dict[str, Any]]:
        """获取优化状态"""
        if task_id not in self._optimization_tasks:
            return None

        task = self._optimization_tasks[task_id]
        return {
            'task_id': task_id,
            'status': task.status.value,
            'progress': task.progress,
            'created_at': task.created_at,
            'started_at': task.started_at,
            'completed_at': task.completed_at,
            'error_message': task.error_message,
            'iterations_completed': len(task.optimization_history)
        }

    def get_optimization_result(self, task_id: str) -> Optional[Dict[str, Any]]:
        """获取优化结果"""
        if task_id not in self._optimization_tasks:
            return None

        task = self._optimization_tasks[task_id]
        return {
            'best_parameters': __import__('copy').deepcopy(task.best_parameters),
            'best_performance': __import__('copy').deepcopy(task.best_performance),
            'optimization_history': __import__('copy').deepcopy(task.optimization_history),
            # 全量数据选参无 OOS 复评: 样本内最优必须明示
            'evaluation_scope': 'in_sample',
            'oos_validated': False,
        }

    def cancel_optimization(self, task_id: str) -> bool:
        """取消优化. Unknown/terminal -> False (no fake success)."""
        try:
            _task = self._optimization_tasks.get(task_id)
            if _task is None and task_id not in self._running_optimizations:
                logger.warning(f"取消优化: 任务不存在 {task_id}")
                return False
            if _task is not None and _task.status in (
                    OptimizationStatus.COMPLETED, OptimizationStatus.FAILED,
                    OptimizationStatus.CANCELLED):
                return False
            if _task is not None:
                _task.cancel_requested = True
            if task_id in self._running_optimizations:
                if _task is not None:
                    _task.status = OptimizationStatus.CANCELLING
                self._running_optimizations[task_id].cancel()
                logger.info(f"优化取消已请求(运行中): {task_id}")
                return True
            if _task is not None:
                _task.status = OptimizationStatus.CANCELLED
                _task.completed_at = datetime.now()
            logger.info(f"优化任务已取消: {task_id}")
            return True

        except Exception as e:
            logger.error(f"取消优化任务失败: {e}")
            return False

    def get_optimization_results(self, task_id: str) -> Optional[Dict[str, Any]]:
        """获取优化结果"""
        try:
            if task_id not in self._optimization_tasks:
                logger.warning(f"优化任务不存在: {task_id}")
                return None

            task = self._optimization_tasks[task_id]
            
            if task.status != OptimizationStatus.COMPLETED:
                logger.warning(f"优化任务未完成: {task_id}, 状态: {task.status}")
                return None

            # 提取优化结果
            results = {
                'task_id': task_id,
                'strategy_id': task.strategy_config.strategy_id,
                'status': task.status.value,
                'best_params': __import__('copy').deepcopy(task.best_parameters),
                'best_metric_value': getattr(task.best_performance, task.optimization_params.get('target_metric', 'total_return'), None),
                'evaluation_scope': 'in_sample',
                'oos_validated': False,
                'target_metric': task.optimization_params.get('target_metric', 'total_return'),
                'total_iterations': len(task.optimization_history),
                'started_at': task.started_at.isoformat() if task.started_at else None,
                'completed_at': task.completed_at.isoformat() if task.completed_at else None,
                'duration_seconds': (task.completed_at - task.started_at).total_seconds() if task.started_at and task.completed_at else None
            }

            logger.info(f"获取优化结果成功: {task_id}")
            return results

        except Exception as e:
            logger.error(f"获取优化结果失败: {e}")
            return None

    def apply_strategy_parameters(self, strategy_id: str, parameters: Dict[str, Any]) -> bool:
        """应用策略参数: 走统一更新通道(复合键查找+持久化回滚)"""
        if not isinstance(parameters, dict):
            return False
        return self.update_strategy_config(strategy_id, parameters=parameters)

    # 策略评估服务
    def evaluate_strategy_performance(self, strategy_id: str, owner_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """评估策略性能。R5: owner_id 非空时只评估本租户策略,
        防 ai_recommend 跨租户泄漏他人回测绩效。"""
        try:
            _cfg = self._config_by_id(strategy_id, owner_id)
            if _cfg is None or not self._config_visible(owner_id, _cfg):
                return None

            # 获取该策略的所有回测结果
            # R8: 同 strategy_id 不同租户任务须按 config owner 过滤,
            # 否则本租户同名配置会聚合到他人回测绩效
            strategy_backtests = [task for task in self._backtest_tasks.values()
                                  if task.strategy_config.strategy_id == strategy_id
                                  and self._config_visible(owner_id, task.strategy_config)
                                  and task.status == BacktestStatus.COMPLETED]

            if not strategy_backtests:
                return None

            # 计算统计指标
            performances = [task.result for task in strategy_backtests if task.result]

            if not performances:
                return None

            def _safe_float(value):
                if value is None:
                    return None
                if hasattr(value, 'iloc'):
                    try:
                        if len(value) == 0:
                            return None
                        value = value.iloc[0]
                    except (TypeError, ValueError, IndexError):
                        return None
                try:
                    v = float(value)
                except (TypeError, ValueError):
                    return None
                return v if np.isfinite(v) else None

            def _valid(attr):
                return [v for v in (_safe_float(getattr(p, attr)) for p in performances)
                        if v is not None]

            total_returns = _valid('total_return')
            sharpe_ratios = _valid('sharpe_ratio')
            max_drawdowns = [abs(v) for v in _valid('max_drawdown')]  # 幅度口径,负号不翻转风险调整收益
            win_rates = _valid('win_rate')
            _n = len(performances)
            valid_counts = {'total_return': len(total_returns),
                            'sharpe_ratio': len(sharpe_ratios),
                            'max_drawdown': len(max_drawdowns),
                            'win_rate': len(win_rates)}
            missing_counts = {k: _n - v for k, v in valid_counts.items()}

            def _mean(xs):
                return float(np.mean(xs)) if xs else None

            _avg_ret, _avg_dd = _mean(total_returns), _mean(max_drawdowns)
            evaluation = {
                'strategy_id': strategy_id,
                'total_backtests': _n,
                'valid_counts': valid_counts,
                'missing_counts': missing_counts,
                'performance_stats': {
                    'avg_total_return': _avg_ret,
                    'std_total_return': float(np.std(total_returns)) if total_returns else None,
                    'min_total_return': float(np.min(total_returns)) if total_returns else None,
                    'max_total_return': float(np.max(total_returns)) if total_returns else None,
                    'avg_sharpe_ratio': _mean(sharpe_ratios),
                    'avg_max_drawdown': _avg_dd,
                    'avg_win_rate': _mean(win_rates),
                },
                'consistency_score': (1 - (np.std(total_returns) / np.mean(total_returns))
                                      if total_returns and np.mean(total_returns) != 0 else None),
                'risk_adjusted_return': (_avg_ret / (_avg_dd + 0.01)
                                         if _avg_ret is not None and _avg_dd is not None else None),
                'evaluation_date': datetime.now()
            }

            return evaluation

        except Exception as e:
            logger.error(f"评估策略性能失败: {e}")
            return None

    def compare_strategies(self, strategy_ids: List[str], owner_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """比较多个策略"""
        try:
            evaluations = {}
            excluded = []

            for strategy_id in strategy_ids:
                evaluation = self.evaluate_strategy_performance(strategy_id, owner_id=owner_id)
                if evaluation:
                    evaluations[strategy_id] = evaluation
                else:
                    excluded.append({'strategy_id': strategy_id,
                                     'reason': 'no_evaluation'})

            if not evaluations:
                return None

            # 生成比较报告
            comparison = {
                'strategies': evaluations,
                'rankings': {
                    'by_total_return': sorted(evaluations.keys(),
                                              key=lambda s: (evaluations[s]['performance_stats']['avg_total_return'] if evaluations[s]['performance_stats']['avg_total_return'] is not None else float('-inf')),
                                              reverse=True),
                    'by_sharpe_ratio': sorted(evaluations.keys(),
                                              key=lambda s: (evaluations[s]['performance_stats']['avg_sharpe_ratio'] if evaluations[s]['performance_stats']['avg_sharpe_ratio'] is not None else float('-inf')),
                                              reverse=True),
                    'by_consistency': sorted(evaluations.keys(),
                                             key=lambda s: (evaluations[s]['consistency_score'] if evaluations[s]['consistency_score'] is not None else float('-inf')),
                                             reverse=True),
                    'by_risk_adjusted_return': sorted(evaluations.keys(),
                                                      key=lambda s: (evaluations[s]['risk_adjusted_return'] if evaluations[s]['risk_adjusted_return'] is not None else float('-inf')),
                                                      reverse=True)
                },
                'excluded': excluded,
                'comparison_date': datetime.now()
            }

            return comparison

        except Exception as e:
            logger.error(f"比较策略失败: {e}")
            return None

    # 辅助方法
    def _cleanup_strategy_tasks(self, strategy_id: str) -> None:
        """清理策略相关的任务"""
        # 清理回测任务
        backtest_tasks_to_remove = [task_id for task_id, task in self._backtest_tasks.items()
                                    if task.strategy_config.strategy_id == strategy_id]
        for task_id in backtest_tasks_to_remove:
            self.cancel_backtest(task_id)
            del self._backtest_tasks[task_id]

        # 清理优化任务
        optimization_tasks_to_remove = [task_id for task_id, task in self._optimization_tasks.items()
                                        if task.strategy_config.strategy_id == strategy_id]
        for task_id in optimization_tasks_to_remove:
            self.cancel_optimization(task_id)
            del self._optimization_tasks[task_id]

    def get_service_status(self) -> Dict[str, Any]:
        """获取服务状态"""
        _degraded = bool(getattr(self, '_load_degraded', False))
        return {
            'service_name': 'StrategyService',
            'status': 'degraded' if _degraded else 'running',
            'load_error': getattr(self, '_load_error', None),
            'load_skipped_rows': getattr(self, '_load_skipped_rows', 0),
            'plugin_types_count': len(self._plugin_factories),
            'strategy_configs_count': len(self._strategy_configs),
            'active_backtests': len(self._running_backtests),
            'active_optimizations': len(self._running_optimizations),
            'total_backtest_tasks': len(self._backtest_tasks),
            'total_optimization_tasks': len(self._optimization_tasks),
            'performance_cache_size': len(self._performance_cache),
            'last_update': getattr(self, '_load_at', None).isoformat() if getattr(self, '_load_at', None) else None
        }

    def get_performance_metrics(self) -> Dict[str, Any]:
        """获取性能监控指标"""
        try:
            # 系统资源指标
            cpu_usage = psutil.cpu_percent(interval=0.1)
            mem_usage = psutil.virtual_memory().percent
            available_mem_gb = psutil.virtual_memory().available / (1024 ** 3)
            
            # 任务执行统计
            backtest_stats = self._calculate_task_statistics(self._backtest_tasks, BacktestStatus)
            optimization_stats = self._calculate_task_statistics(self._optimization_tasks, OptimizationStatus)
            
            # 插件使用统计
            plugin_stats = self._calculate_plugin_statistics()
            
            # 性能阈值检查
            threshold_checks = self._check_performance_thresholds(cpu_usage, mem_usage, available_mem_gb)
            
            return {
                'system_metrics': {
                    'cpu_usage': cpu_usage,
                    'memory_usage': mem_usage,
                    'available_memory_gb': available_mem_gb,
                    'cpu_count': os.cpu_count() or 4,
                    'load_average': os.getloadavg() if hasattr(os, 'getloadavg') else None
                },
                'task_metrics': {
                    'backtest': backtest_stats,
                    'optimization': optimization_stats
                },
                'plugin_metrics': plugin_stats,
                'concurrency_metrics': {
                    'max_concurrent_backtests': self._max_concurrent_backtests,
                    'max_concurrent_optimizations': self._max_concurrent_optimizations,
                    'current_backtests': len(self._running_backtests),
                    'current_optimizations': len(self._running_optimizations)
                },
                'cache_metrics': {
                    'performance_cache_size': len(self._performance_cache),
                    'plugin_info_cache_size': len(self._plugin_info_cache),
                    'instance_pool_size': sum(len(pool) for pool in self._plugin_instance_pool.values())
                },
                'threshold_checks': threshold_checks,
                'timestamp': datetime.now().isoformat()
            }
        except Exception as e:
            logger.error(f"获取性能指标失败: {e}")
            return {
                'error': str(e),
                'timestamp': datetime.now().isoformat()
            }

    def _calculate_task_statistics(self, tasks: Dict, status_enum) -> Dict[str, Any]:
        """计算任务统计信息"""
        try:
            total = len(tasks)
            if total == 0:
                return {
                    'total': 0,
                    'by_status': {},
                    'avg_duration_seconds': None,
                    'success_rate': None
                }

            # 单次遍历: 状态计数 + 完成列表 + 失败计数
            by_status = {}
            completed_tasks = []
            failed_count = 0
            for task in tasks.values():
                status_value = task.status.value if hasattr(task.status, 'value') else task.status
                by_status[status_value] = by_status.get(status_value, 0) + 1
                if task.status == status_enum.COMPLETED:
                    completed_tasks.append(task)
                elif task.status == status_enum.FAILED:
                    failed_count += 1

            # 计算平均执行时间
            avg_duration = 0
            if completed_tasks:
                durations = [(task.completed_at - task.started_at).total_seconds() for task in completed_tasks if task.started_at and task.completed_at]
                avg_duration = np.mean(durations) if durations else None

            # 计算成功率
            success_count = len(completed_tasks)
            success_rate = success_count / (success_count + failed_count) if (success_count + failed_count) > 0 else None

            return {
                'total': total,
                'by_status': by_status,
                'avg_duration_seconds': round(avg_duration,2) if avg_duration is not None else None,
                'success_rate': round(success_rate,4) if success_rate is not None else None
            }
        except Exception as e:
            logger.error(f"计算任务统计失败: {e}")
            return {'error': str(e)}

    def _calculate_plugin_statistics(self) -> Dict[str, Any]:
        """计算插件统计信息"""
        try:
            plugin_stats = {
                'total_plugins': len(self._strategy_plugins),
                'by_status': {},
                'by_type': {},
                'total_usage_count': 0,
                'total_error_count': 0,
                'instance_pool_stats': {}
            }

            # 单次遍历: 状态 + 类型 + 使用统计
            for plugin_info in self._strategy_plugins.values():
                status_value = plugin_info.status.value if hasattr(plugin_info.status, 'value') else plugin_info.status
                plugin_stats['by_status'][status_value] = plugin_stats['by_status'].get(status_value, 0) + 1
                plugin_type = plugin_info.plugin_type
                plugin_stats['by_type'][plugin_type] = plugin_stats['by_type'].get(plugin_type, 0) + 1
                plugin_stats['total_usage_count'] += plugin_info.usage_count
                plugin_stats['total_error_count'] += plugin_info.error_count

            # 实例池统计
            for plugin_type, pool in self._plugin_instance_pool.items():
                plugin_stats['instance_pool_stats'][plugin_type] = {
                    'pool_size': len(pool),
                    'max_size': self._instance_pool_max_size
                }

            return plugin_stats
        except Exception as e:
            logger.error(f"计算插件统计失败: {e}")
            return {'error': str(e)}

    def _check_performance_thresholds(self, cpu_usage: float, mem_usage: float, available_mem_gb: float) -> Dict[str, Any]:
        """检查性能阈值"""
        try:
            warnings = []
            alerts = []
            
            # CPU使用率检查
            if cpu_usage > 90:
                alerts.append({
                    'type': 'cpu_usage',
                    'severity': 'critical',
                    'current_value': cpu_usage,
                    'threshold': 90,
                    'message': f'CPU使用率过高: {cpu_usage:.1f}%'
                })
            elif cpu_usage > 75:
                warnings.append({
                    'type': 'cpu_usage',
                    'severity': 'warning',
                    'current_value': cpu_usage,
                    'threshold': 75,
                    'message': f'CPU使用率较高: {cpu_usage:.1f}%'
                })
            
            # 内存使用率检查
            if mem_usage > 90:
                alerts.append({
                    'type': 'memory_usage',
                    'severity': 'critical',
                    'current_value': mem_usage,
                    'threshold': 90,
                    'message': f'内存使用率过高: {mem_usage:.1f}%'
                })
            elif mem_usage > 80:
                warnings.append({
                    'type': 'memory_usage',
                    'severity': 'warning',
                    'current_value': mem_usage,
                    'threshold': 80,
                    'message': f'内存使用率较高: {mem_usage:.1f}%'
                })
            
            # 可用内存检查
            if available_mem_gb < 1.0:
                alerts.append({
                    'type': 'available_memory',
                    'severity': 'critical',
                    'current_value': available_mem_gb,
                    'threshold': 1.0,
                    'message': f'可用内存不足: {available_mem_gb:.2f}GB'
                })
            elif available_mem_gb < 2.0:
                warnings.append({
                    'type': 'available_memory',
                    'severity': 'warning',
                    'current_value': available_mem_gb,
                    'threshold': 2.0,
                    'message': f'可用内存较低: {available_mem_gb:.2f}GB'
                })
            
            # 任务队列检查
            pending_backtests = sum(1 for task in self._backtest_tasks.values() 
                                 if task.status == BacktestStatus.PENDING)
            if pending_backtests > 10:
                warnings.append({
                    'type': 'pending_tasks',
                    'severity': 'warning',
                    'current_value': pending_backtests,
                    'threshold': 10,
                    'message': f'待处理回测任务过多: {pending_backtests}'
                })
            
            # 插件错误率检查
            total_usage = sum(plugin.usage_count for plugin in self._strategy_plugins.values())
            total_errors = sum(plugin.error_count for plugin in self._strategy_plugins.values())
            if total_usage > 0:
                error_rate = total_errors / total_usage
                if error_rate > 0.1:  # 错误率超过10%
                    alerts.append({
                        'type': 'plugin_error_rate',
                        'severity': 'critical',
                        'current_value': error_rate,
                        'threshold': 0.1,
                        'message': f'插件错误率过高: {error_rate*100:.1f}%'
                    })
                elif error_rate > 0.05:  # 错误率超过5%
                    warnings.append({
                        'type': 'plugin_error_rate',
                        'severity': 'warning',
                        'current_value': error_rate,
                        'threshold': 0.05,
                        'message': f'插件错误率较高: {error_rate*100:.1f}%'
                    })
            
            return {
                'status': 'healthy' if not alerts and not warnings else 'warning' if not alerts else 'critical',
                'warnings_count': len(warnings),
                'alerts_count': len(alerts),
                'warnings': warnings,
                'alerts': alerts
            }
        except Exception as e:
            logger.error(f"检查性能阈值失败: {e}")
            return {
                'status': 'error',
                'error': str(e)
            }

    def get_performance_report(self) -> Dict[str, Any]:
        """获取性能报告"""
        try:
            metrics = self.get_performance_metrics()
            
            # 生成性能评分
            system_score = self._calculate_system_score(metrics)
            task_score = self._calculate_task_score(metrics)
            plugin_score = self._calculate_plugin_score(metrics)
            
            # R5: 任一组件无数据(None)则总分未知,不拼假A级
            _parts = [x for x in (system_score, task_score, plugin_score) if x is not None]
            overall_score = (sum(_parts) / len(_parts)) if len(_parts) == 3 else None
            
            # 生成建议
            recommendations = self._generate_performance_recommendations(metrics)
            
            return {
                'overall_score': (round(overall_score, 2) if overall_score is not None else None),
                'degraded': overall_score is None,
                'component_scores': {
                    'system': (round(system_score, 2) if system_score is not None else None),
                    'tasks': (round(task_score, 2) if task_score is not None else None),
                    'plugins': (round(plugin_score, 2) if plugin_score is not None else None)
                },
                'performance_grade': (self._get_performance_grade(overall_score)
                                      if overall_score is not None else 'unknown'),
                'metrics': metrics,
                'recommendations': recommendations,
                'report_time': datetime.now().isoformat()
            }
        except Exception as e:
            logger.error(f"生成性能报告失败: {e}")
            return {
                'error': str(e),
                'report_time': datetime.now().isoformat()
            }

    def _calculate_system_score(self, metrics: Dict[str, Any]) -> float:
        """计算系统资源评分"""
        try:
            system_metrics = metrics.get('system_metrics', {})
            cpu_usage = system_metrics.get('cpu_usage')
            mem_usage = system_metrics.get('memory_usage')
            available_mem = system_metrics.get('available_memory_gb')
            import math as _m
            if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not _m.isfinite(v) for v in (cpu_usage,mem_usage,available_mem)):
                return None
            if not (0<=cpu_usage<=100 and 0<=mem_usage<=100 and available_mem>=0):
                return None
            
            # CPU评分（使用率越低越好）
            cpu_score = max(0, 100 - cpu_usage)
            
            # 内存评分（使用率越低越好）
            mem_score = max(0, 100 - mem_usage)
            
            # 可用内存评分（越多越好，8GB为满分）
            mem_available_score = min(100, available_mem * 12.5)
            
            return (cpu_score + mem_score + mem_available_score) / 3
        except Exception as e:
            logger.error(f"计算系统评分失败: {e}")
            return None

    def _calculate_task_score(self, metrics: Dict[str, Any]) -> float:
        """计算任务执行评分"""
        try:
            task_metrics = metrics.get('task_metrics', {})
            backtest_stats = task_metrics.get('backtest', {})
            optimization_stats = task_metrics.get('optimization', {})
            
            backtest_success_rate = backtest_stats.get('success_rate')
            optimization_success_rate = optimization_stats.get('success_rate')
            import math as _m
            if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not _m.isfinite(v) or not (0<=v<=1) for v in (backtest_success_rate,optimization_success_rate)):
                return None
            success_score = (backtest_success_rate + optimization_success_rate) / 2 * 100
            
            # 待处理任务评分（越少越好）
            pending_backtests = backtest_stats.get('by_status', {}).get('pending', 0)
            pending_optimizations = optimization_stats.get('by_status', {}).get('pending', 0)
            if any(isinstance(v,bool) or not isinstance(v,int) or v<0 for v in (pending_backtests,pending_optimizations)):
                return None
            pending_penalty = min(30, (pending_backtests + pending_optimizations) * 3)
            
            return max(0, success_score - pending_penalty)
        except Exception as e:
            logger.error(f"计算任务评分失败: {e}")
            return None

    def _calculate_plugin_score(self, metrics: Dict[str, Any]) -> float:
        """计算插件健康度评分"""
        try:
            plugin_metrics = metrics.get('plugin_metrics', {})
            total_errors = plugin_metrics.get('total_error_count')
            total_usage = plugin_metrics.get('total_usage_count')
            if isinstance(total_errors,bool) or isinstance(total_usage,bool) or not isinstance(total_errors,(int,float)) or not isinstance(total_usage,(int,float)) or total_errors<0 or not total_usage or total_usage<0:
                return None
            import math as _m
            if not (_m.isfinite(total_errors) and _m.isfinite(total_usage)):
                return None
            
            # 错误率评分（错误率越低越好）
            error_rate = total_errors / total_usage if total_usage > 0 else 0
            error_score = max(0, 100 - error_rate * 1000)
            
            return error_score
        except Exception as e:
            logger.error(f"计算插件评分失败: {e}")
            return None

    def _get_performance_grade(self, score: float) -> str:
        """获取性能等级"""
        import math as _m
        if isinstance(score,bool) or not isinstance(score,(int,float)) or not _m.isfinite(score):
            return 'unknown'
        if score >= 90:
            return 'A+ (优秀)'
        elif score >= 80:
            return 'A (良好)'
        elif score >= 70:
            return 'B (中等)'
        elif score >= 60:
            return 'C (一般)'
        else:
            return 'D (需改进)'

    def _generate_performance_recommendations(self, metrics: Dict[str, Any]) -> List[str]:
        """生成性能优化建议"""
        recommendations = []
        
        try:
            threshold_checks = metrics.get('threshold_checks', {})
            alerts = threshold_checks.get('alerts', [])
            warnings = threshold_checks.get('warnings', [])
            
            # 处理告警
            for alert in alerts:
                alert_type = alert.get('type')
                if alert_type == 'cpu_usage':
                    recommendations.append("建议：减少并发回测任务数量，或升级CPU资源")
                elif alert_type == 'memory_usage' or alert_type == 'available_memory':
                    recommendations.append("建议：清理缓存，减少数据加载量，或增加内存")
                elif alert_type == 'plugin_error_rate':
                    recommendations.append("建议：检查插件实现，修复错误，或更换插件")
            
            # 处理警告
            for warning in warnings:
                warning_type = warning.get('type')
                if warning_type == 'cpu_usage':
                    recommendations.append("建议：监控CPU使用率，避免长时间高负载")
                elif warning_type == 'memory_usage' or warning_type == 'available_memory':
                    recommendations.append("建议：优化内存使用，定期清理无用数据")
                elif warning_type == 'pending_tasks':
                    recommendations.append("建议：增加并发处理能力，或优化任务调度")
                elif warning_type == 'plugin_error_rate':
                    recommendations.append("建议：检查插件日志，优化插件性能")
            
            # 系统资源建议
            system_metrics = metrics.get('system_metrics', {})
            cpu_usage = system_metrics.get('cpu_usage', 0)
            mem_usage = system_metrics.get('memory_usage', 0)
            
            if cpu_usage < 30 and mem_usage < 40:
                recommendations.append("系统资源充足，可以考虑增加并发任务数量")
            
            # 缓存建议
            cache_metrics = metrics.get('cache_metrics', {})
            if cache_metrics.get('performance_cache_size', 0) > 1000:
                recommendations.append("建议：定期清理性能缓存，避免占用过多内存")
            
            if not recommendations:
                recommendations.append("系统运行状态良好，无需特殊优化")
            
        except Exception as e:
            logger.error(f"生成性能建议失败: {e}")
            recommendations.append("无法生成性能建议")
        
        return recommendations

    # ===========================================
    # 策略模板管理
    # ===========================================
    
    def _load_builtin_templates(self) -> None:
        """加载内置策略模板"""
        try:
            # 定义内置模板
            builtin_templates = [
                StrategyTemplate(
                    template_id="ma_crossover",
                    name="MA交叉策略",
                    description="基于移动平均线的经典交叉策略，适合趋势明显的市场",
                    plugin_type="factorweave",
                    default_parameters={
                        "fast_period": 10,
                        "slow_period": 20,
                        "signal_period": 5
                    },
                    parameter_descriptions={
                        "fast_period": "快速移动平均线周期",
                        "slow_period": "慢速移动平均线周期",
                        "signal_period": "信号平滑周期"
                    },
                    tags=["趋势", "经典", "适合新手"],
                    category="trend",
                    is_builtin=True
                ),
                StrategyTemplate(
                    template_id="macd_strategy",
                    name="MACD策略",
                    description="基于MACD指标的动量策略，捕捉趋势转折点",
                    plugin_type="factorweave",
                    default_parameters={
                        "fast_period": 12,
                        "slow_period": 26,
                        "signal_period": 9
                    },
                    parameter_descriptions={
                        "fast_period": "快速EMA周期",
                        "slow_period": "慢速EMA周期",
                        "signal_period": "信号线周期"
                    },
                    tags=["动量", "经典", "趋势跟踪"],
                    category="momentum",
                    is_builtin=True
                ),
                StrategyTemplate(
                    template_id="rsi_strategy",
                    name="RSI策略",
                    description="基于RSI指标的超买超卖策略，适合震荡市场",
                    plugin_type="factorweave",
                    default_parameters={
                        "rsi_period": 14,
                        "overbought": 70,
                        "oversold": 30
                    },
                    parameter_descriptions={
                        "rsi_period": "RSI计算周期",
                        "overbought": "超买阈值",
                        "oversold": "超卖阈值"
                    },
                    tags=["震荡", "反转", "风险控制"],
                    category="reversion",
                    is_builtin=True
                ),
                StrategyTemplate(
                    template_id="vwap_reversion",
                    name="VWAP均值回归策略",
                    description="基于VWAP的均值回归策略，适合日内交易",
                    plugin_type="vwap_reversion",
                    default_parameters={
                        "lookback_period": 20,
                        "entry_threshold": 0.02,
                        "exit_threshold": 0.01
                    },
                    parameter_descriptions={
                        "lookback_period": "回望周期",
                        "entry_threshold": "入场阈值（相对于VWAP的偏差）",
                        "exit_threshold": "出场阈值"
                    },
                    tags=["日内", "均值回归", "高频"],
                    category="intraday",
                    is_builtin=True
                ),
                StrategyTemplate(
                    template_id="adj_momentum",
                    name="复权价格动量策略",
                    description="基于复权价格的动量策略，捕捉强势股票",
                    plugin_type="adj_momentum",
                    default_parameters={
                        "lookback_period": 20,
                        "momentum_threshold": 0.05,
                        "top_n": 10
                    },
                    parameter_descriptions={
                        "lookback_period": "动量计算周期",
                        "momentum_threshold": "动量阈值",
                        "top_n": "选股数量"
                    },
                    tags=["动量", "选股", "趋势"],
                    category="momentum",
                    is_builtin=True
                )
            ]
            
            # 加载内置模板
            for template in builtin_templates:
                self._strategy_templates[self._key(None, template.template_id)] = template
            
            logger.info(f"已加载 {len(builtin_templates)} 个内置策略模板")
            
        except Exception as e:
            logger.error(f"加载内置策略模板失败: {e}")
    
    def _validate_template(self, template) -> bool:
        """模板共用校验(iter224B):create/update/load同一口径。

        name非空/plugin_type须在已加载factories(裸构造无注册表时
        无法核验不误杀,真实服务__init__必加载)/参数有限JSON/
        parameter_descriptions须dict[str,str]/时间过future_gate。
        """
        try:
            if not isinstance(template, StrategyTemplate):
                return False
            if not self._valid_id(template.template_id):
                return False
            if not isinstance(template.name, str) or not template.name.strip() \
                    or len(template.name) > 500:
                return False
            if not isinstance(template.description, str) \
                    or not isinstance(template.category, str) \
                    or not template.category.strip():
                return False
            if not isinstance(template.plugin_type, str) \
                    or not template.plugin_type.strip():
                return False
            _factories = getattr(self, '_plugin_factories', None)
            if isinstance(_factories, dict) and template.plugin_type not in _factories:
                logger.warning(f"模板plugin_type不在factories拒绝: {template.plugin_type!r}")
                return False
            if not isinstance(template.default_parameters, dict) \
                    or not all(isinstance(k, str) for k in template.default_parameters):
                return False
            from core.strict_json import reject_nonfinite_values
            reject_nonfinite_values(template.default_parameters)
            json.dumps(template.default_parameters, ensure_ascii=False, allow_nan=False)
            if not isinstance(template.parameter_descriptions, dict) \
                    or not all(isinstance(k, str) and isinstance(v, str)
                               for k, v in template.parameter_descriptions.items()):
                return False
            if template.icon is not None and not isinstance(template.icon, str):
                return False
            if template.owner_id is not None and (
                    not isinstance(template.owner_id, str) or not template.owner_id.strip()):
                return False
            if not isinstance(template.is_builtin, bool):
                return False
            from core.future_gate import moment_is_future
            for _ts in (template.created_at, template.updated_at):
                if not isinstance(_ts, datetime) or moment_is_future(_ts):
                    logger.warning(f"模板时间非法/未来拒绝: {_ts!r}")
                    return False
            if (template.created_at.tzinfo is None) != (template.updated_at.tzinfo is None):
                return False
            if template.updated_at < template.created_at:
                return False
            return True
        except Exception as e:
            logger.warning(f"模板校验失败: {e}")
            return False

    def _persist_custom_templates_groups(self) -> bool:
        """R5: 持锁+唯一临时文件+返回成败(原吞异常报成功/并发同tmp截断)。"""
        path = getattr(self, '_template_store_path', None)
        if path is None:
            return True
        with getattr(self, '_template_lock', threading.RLock()):
            try:
                data = {'templates': [asdict(t) for t in self._strategy_templates.values() if not t.is_builtin],
                        'groups': [asdict(g) for g in self._strategy_groups.values() if not g.is_builtin]}
                for rows in data.values():
                    for r in rows:
                        for k, v in list(r.items()):
                            if isinstance(v, datetime):
                                r[k] = v.isoformat()
                path.parent.mkdir(parents=True, exist_ok=True)
                import tempfile
                fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix='.tmp')
                try:
                    _text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
                    from core.strict_json import strict_json_loads as _sj224
                    _back = _sj224(_text)  # 回读验证:非法JSON不落盘毒化整表
                    if not isinstance(_back, dict) \
                            or len(_back.get('templates', [])) != len(data['templates']) \
                            or len(_back.get('groups', [])) != len(data['groups']):
                        raise ValueError('模板落盘回读验证不一致')
                    with os.fdopen(fd, 'w', encoding='utf-8') as f:
                        f.write(_text)
                    os.chmod(tmp_name, 0o600)
                    os.replace(tmp_name, path)
                finally:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
                return True
            except Exception as e:
                logger.error(f"持久化模板/分组失败: {e}")
                return False

    _MAX_TEMPLATE_STORE_BYTES = 8 * 1024 * 1024
    _MAX_TEMPLATES_PER_LOAD = 1000
    _MAX_GROUPS_PER_LOAD = 1000

    def _load_custom_templates_groups(self) -> None:
        path = getattr(self, '_template_store_path', None)
        if path is None or not path.exists():
            return
        try:
            # bounded read + strict_json重复键拒绝
            with open(path, 'rb') as _f:
                _raw = _f.read(self._MAX_TEMPLATE_STORE_BYTES + 1)
            if len(_raw) > self._MAX_TEMPLATE_STORE_BYTES:
                raise ValueError(
                    f'模板/分组文件超上限{self._MAX_TEMPLATE_STORE_BYTES}')
            from core.strict_json import strict_json_loads
            data = strict_json_loads(_raw.decode('utf-8'))
            if not isinstance(data, dict):
                raise ValueError('模板/分组文件须JSON对象')
            _bad = 0
            for _list_key, _cap in (('templates', self._MAX_TEMPLATES_PER_LOAD),
                                    ('groups', self._MAX_GROUPS_PER_LOAD)):
                _rows = data.get(_list_key, [])
                if not isinstance(_rows, list):
                    _bad += 1
                    logger.warning(f"跳过坏{_list_key}: 须list")
                    data[_list_key] = []
                elif len(_rows) > _cap:
                    _bad += len(_rows) - _cap
                    logger.warning(f"{_list_key}超上限{_cap},超出计bad")
                    data[_list_key] = _rows[:_cap]
            _seen_t = set()
            for r in data.get('templates', []):
                try:
                    if not isinstance(r, dict):
                        raise ValueError('模板行须对象')
                    r = {k: v for k, v in r.items()
                         if k in StrategyTemplate.__dataclass_fields__}
                    for k in ('created_at', 'updated_at'):
                        if isinstance(r.get(k), str):
                            r[k] = datetime.fromisoformat(r[k])
                    r['is_builtin'] = False
                    t = StrategyTemplate(**r)
                    if not self._validate_template(t) \
                            or not isinstance(t.tags, list) \
                            or len(t.tags) > self.MAX_TAGS_PER_CONFIG \
                            or not self._item_within_cap(t, self.MAX_TEMPLATE_BYTES):
                        raise ValueError('模板行不合法/超限')
                    _k = self._key(t.owner_id, t.template_id)
                    if _k in _seen_t or _k in self._strategy_templates:
                        raise ValueError(f'重复模板身份: {t.template_id}')
                    _seen_t.add(_k)
                    self._strategy_templates[_k] = t
                except Exception as _e:
                    _bad += 1
                    logger.warning(f"跳过坏模板行: {_e}")
            _seen_g = set()
            for r in data.get('groups', []):
                try:
                    if not isinstance(r, dict):
                        raise ValueError('分组行须对象')
                    r = {k: v for k, v in r.items()
                         if k in StrategyGroup.__dataclass_fields__}
                    if isinstance(r.get('created_at'), str):
                        r['created_at'] = datetime.fromisoformat(r['created_at'])
                    r['is_builtin'] = False
                    g = StrategyGroup(**r)
                    if not self._valid_id(g.group_id) \
                            or not self._item_within_cap(g, self.MAX_GROUP_BYTES):
                        raise ValueError('分组行不合法/超限')
                    _k = self._key(g.owner_id, g.group_id)
                    if _k in _seen_g or _k in self._strategy_groups:
                        raise ValueError(f'重复分组身份: {g.group_id}')
                    _seen_g.add(_k)
                    self._strategy_groups[_k] = g
                except Exception as _e:
                    _bad += 1
                    logger.warning(f"跳过坏分组行: {_e}")
            self._template_load_bad_count = _bad
            if _bad:
                self._load_degraded = True
                self._template_load_degraded = True
                self._load_error = f'模板/分组坏行{_bad}条已跳过,部分加载'
        except Exception as e:
            self._load_degraded = True
            self._template_load_degraded = True
            self._template_load_bad_count = \
                getattr(self, '_template_load_bad_count', 0) + 1
            self._load_error = f'加载自定义模板/分组失败: {e}'
            logger.error(f"加载自定义模板/分组失败(保留内置): {e}")

    @staticmethod
    def _visible(owner_id: Optional[str], item) -> bool:
        # owner_id=None is the local/admin caller (GUI, explicit admin tenant).
        return owner_id is None or getattr(item, 'is_builtin', False) or getattr(item, 'owner_id', None) == owner_id

    @staticmethod
    def _config_visible(owner_id: Optional[str], config) -> bool:
        return owner_id is None or config.metadata.get('owner_id') == owner_id

    # R6: (owner,id) 复合键。owner ''=本地/内置; 租户同 id 互不撞车, 租户自有项遮蔽同名内置项。
    @staticmethod
    def _valid_id(item_id) -> bool:
        # R6: 空/超长/含路径分隔与控制字符的 ID 不可创建(空 ID 会被首租户占死且不可达)
        return (isinstance(item_id, str) and 0 < len(item_id.strip()) <= 128
                and item_id.strip() == item_id
                and not any(c in item_id for c in '/\\\x00')
                and all(ord(c) >= 32 for c in item_id))

    @staticmethod
    def _key(owner_id, item_id):
        return (owner_id or '', item_id)

    def _find_key(self, store, item_id, owner_id=None, builtin_fallback=False):
        if owner_id is not None:
            k = self._key(owner_id, item_id)
            if k in store:
                return k
            if builtin_fallback:
                bk = self._key(None, item_id)
                if bk in store and getattr(store[bk], 'is_builtin', False):
                    return bk
            return None
        k = self._key(None, item_id)
        if k in store:
            return k
        return None  # owner=None只认本地项,不串到首个同ID租户(管理员须显式传owner)

    def _config_by_id(self, strategy_id, owner_id=None):
        k = self._find_key(self._strategy_configs, strategy_id, owner_id)
        return self._strategy_configs.get(k) if k is not None else None

    def get_all_templates(self, owner_id: Optional[str] = None) -> List[StrategyTemplate]:
        with self.__dict__.setdefault('_template_lock', threading.RLock()):
            return __import__('copy').deepcopy(
                [t for t in list(self._strategy_templates.values())
                 if self._visible(owner_id, t)])

    def get_template(self, template_id: str, owner_id: Optional[str] = None) -> Optional[StrategyTemplate]:
        k = self._find_key(self._strategy_templates, template_id, owner_id, builtin_fallback=True)
        t = self._strategy_templates.get(k) if k is not None else None
        return __import__('copy').deepcopy(t) if t is not None and self._visible(owner_id, t) else None

    def get_templates_by_category(self, category: str, owner_id: Optional[str] = None) -> List[StrategyTemplate]:
        return [t for t in self.get_all_templates(owner_id) if t.category == category]

    def get_templates_by_tags(self, tags: List[str], owner_id: Optional[str] = None) -> List[StrategyTemplate]:
        return [t for t in self.get_all_templates(owner_id)
                if any(tag in t.tags for tag in tags)]
    
    def create_template(self, template: StrategyTemplate, owner_id: Optional[str] = None) -> bool:
        template = __import__('copy').deepcopy(template)
        with self.__dict__.setdefault('_template_lock', threading.RLock()):
            """创建新模板"""
            try:
                if not self._valid_id(template.template_id):
                    logger.warning(f"模板ID不合法: {template.template_id!r}")
                    return False
                if not self._validate_template(template):
                    logger.warning(f"模板校验不通过拒绝创建: {template.template_id!r}")
                    return False
                _owner = owner_id if owner_id is not None else template.owner_id
                if self._key(_owner, template.template_id) in self._strategy_templates:
                    logger.warning(f"模板 {template.template_id} 已存在")
                    return False
                # R5 租户存储上限: 每租户模板≤200(本地/admin不限)
                if owner_id is not None and sum(
                        1 for t in self._strategy_templates.values()
                        if getattr(t, 'owner_id', None) == owner_id) >= 200:
                    logger.warning(f"租户 {owner_id} 模板数已达上限200")
                    return False
                template.is_builtin = False  # create恒为自定义,防builtin不落盘假成功
                if owner_id is not None:
                    template.owner_id = owner_id
                _tags = self._clean_tags(template.tags)
                if _tags is None or not self._item_within_cap(template, self.MAX_TEMPLATE_BYTES):
                    logger.warning("模板 tags/单项字节超过上限")
                    return False
                template.tags = _tags
                self._strategy_templates[self._key(_owner, template.template_id)] = template
                if not self._persist_custom_templates_groups():
                    del self._strategy_templates[self._key(_owner, template.template_id)]
                    return False  # R5: 落盘失败回滚,不假成功
                logger.info(f"创建策略模板: {template.name}")
                return True
            
            except Exception as e:
                logger.error(f"创建策略模板失败: {e}")
                return False
    
    def update_template(self, template_id: str, template: StrategyTemplate, owner_id: Optional[str] = None) -> bool:
        template = __import__('copy').deepcopy(template)
        with self.__dict__.setdefault('_template_lock', threading.RLock()):
            """更新模板"""
            try:
                _k = self._find_key(self._strategy_templates, template_id, owner_id)
                if _k is None:
                    logger.warning(f"模板 {template_id} 不存在")
                    return False
                existing = self._strategy_templates[_k]
                if getattr(template, 'template_id', None) != template_id or (
                        getattr(template, 'owner_id', None) is not None
                        and template.owner_id != existing.owner_id):
                    logger.warning(f"模板身份不符拒绝更新: {template_id} vs {getattr(template,'template_id',None)!r}")
                    return False
                if existing.is_builtin or not self._visible(owner_id, existing) or (owner_id is not None and existing.owner_id != owner_id):
                    logger.warning(f"不能更新内置/他人模板: {template_id}")
                    return False
                template.owner_id = existing.owner_id
                template.is_builtin = False
                if not self._validate_template(template):
                    logger.warning(f"模板校验不通过拒绝更新: {template_id!r}")
                    return False
                _tags = self._clean_tags(template.tags)
                if _tags is None or not self._item_within_cap(template, self.MAX_TEMPLATE_BYTES):
                    logger.warning("模板 tags/单项字节超过上限")
                    return False
                template.tags = _tags
                # 更新时间戳
                template.updated_at = datetime.now()
                self._strategy_templates[_k] = template
                if not self._persist_custom_templates_groups():
                    self._strategy_templates[_k] = existing  # R6: 落盘失败回滚不假成功
                    return False
                logger.info(f"更新策略模板: {template.name}")
                return True
            
            except Exception as e:
                logger.error(f"更新策略模板失败: {e}")
                return False
    
    def delete_template(self, template_id: str, owner_id: Optional[str] = None) -> bool:
        with self.__dict__.setdefault('_template_lock', threading.RLock()):
            """删除模板"""
            try:
                _k = self._find_key(self._strategy_templates, template_id, owner_id)
                if _k is None:
                    logger.warning(f"模板 {template_id} 不存在")
                    return False
            
                template = self._strategy_templates[_k]
                if template.is_builtin or (owner_id is not None and template.owner_id != owner_id):
                    logger.warning(f"不能删除内置/他人模板: {template_id}")
                    return False
            
                del self._strategy_templates[_k]
                if not self._persist_custom_templates_groups():
                    self._strategy_templates[_k] = template
                    return False
                logger.info(f"删除策略模板: {template_id}")
                return True
            
            except Exception as e:
                logger.error(f"删除策略模板失败: {e}")
                return False
    
    def apply_template(self, template_id: str, strategy_id: str = None, owner_id: Optional[str] = None) -> Optional[StrategyConfig]:
        """应用模板创建策略配置"""
        try:
            template = self.get_template(template_id, owner_id=owner_id)
            if not template:
                logger.warning(f"模板 {template_id} 不存在")
                return None
            if template.plugin_type not in self._plugin_factories:
                logger.warning(f"模板插件类型不存在: {template.plugin_type}")
                return None
            if not isinstance(template.default_parameters, dict):
                return None
            import math as _math
            def _finite_params(v):
                if isinstance(v, bool) or v is None or isinstance(v, str):
                    return True
                if isinstance(v, (int, float)):
                    return _math.isfinite(v)
                if isinstance(v, dict):
                    return all(_finite_params(x) for x in v.values())
                if isinstance(v, (list, tuple)):
                    return all(_finite_params(x) for x in v)
                return True
            if not _finite_params(template.default_parameters):
                logger.warning("模板参数含非有限数值,拒绝套用")
                return None
            _now = datetime.now()
            _tpl_age_days = None
            for _ts in (template.created_at, template.updated_at):
                if isinstance(_ts, datetime):
                    _age = (_now - _ts).total_seconds()
                    if _age < -60:
                        logger.warning("模板时间戳在未来,拒绝套用")
                        return None
                    _tpl_age_days = max(_tpl_age_days or 0, _age / 86400)
            # 生成策略ID
            if not strategy_id:
                strategy_id = f"{template.template_id}_{int(datetime.now().timestamp()*1000)}_{__import__('secrets').token_hex(4)}"
            
            # 创建策略配置
            config = StrategyConfig(
                strategy_id=strategy_id,
                plugin_type=template.plugin_type,
                parameters=__import__('copy').deepcopy(template.default_parameters),
                enabled=False,  # 套用模板默认禁用,须显式启用
                created_at=datetime.now(),
                updated_at=datetime.now(),
                metadata={
                    "template_age_days": _tpl_age_days,
                    "template_stale": (_tpl_age_days is None or _tpl_age_days > 365),
                    "template_id": template.template_id,
                    "template_name": template.name,
                    "description": template.description,
                    "category": template.category,
                    "tags": list(template.tags),
                    "owner_id": owner_id
                }
            )
            
            logger.info(f"应用模板 {template.name} 创建策略: {strategy_id}")
            return config
            
        except Exception as e:
            logger.error(f"应用模板失败: {e}")
            return None
    
    def export_template(self, template_id: str, file_path: str) -> bool:
        """导出模板到文件"""
        try:
            template = self.get_template(template_id)
            if not template:
                logger.warning(f"模板 {template_id} 不存在")
                return False
            
            # 转换为字典
            template_dict = {
                'template_id': template.template_id,
                'name': template.name,
                'description': template.description,
                'plugin_type': template.plugin_type,
                'default_parameters': template.default_parameters,
                'parameter_descriptions': template.parameter_descriptions,
                'tags': template.tags,
                'category': template.category,
                'is_builtin': template.is_builtin,
                'created_at': template.created_at.isoformat() if isinstance(template.created_at, datetime) else None,
                'updated_at': template.updated_at.isoformat() if isinstance(template.updated_at, datetime) else None,
                'exported_at': datetime.now().isoformat()
            }
            
            # 保存到文件
            with open(file_path, 'w', encoding='utf-8') as f:
                json.dump(template_dict, f, ensure_ascii=False, indent=2, allow_nan=False)
            
            logger.info(f"导出模板 {template.name} 到 {file_path}")
            return True
            
        except Exception as e:
            logger.error(f"导出模板失败: {e}")
            return False
    
    def import_template(self, file_path: str) -> Optional[StrategyTemplate]:
        """从文件导入模板(bounded+strict_json,必填缺失不编造默认值)。"""
        try:
            with open(file_path, 'rb') as f:
                _raw = f.read(self.MAX_TEMPLATE_BYTES + 1)
            if len(_raw) > self.MAX_TEMPLATE_BYTES:
                logger.warning("导入模板文件超上限拒绝")
                return None
            from core.strict_json import strict_json_loads
            template_dict = strict_json_loads(_raw.decode('utf-8'))
            if not isinstance(template_dict, dict):
                logger.warning("导入模板须JSON对象")
                return None
            for _req in ('template_id', 'name', 'plugin_type'):
                if not isinstance(template_dict.get(_req), str) \
                        or not template_dict[_req].strip():
                    logger.warning(f"导入模板缺必填{_req}拒绝编造默认值")
                    return None
            if not isinstance(template_dict.get('default_parameters'), dict) \
                    or not isinstance(template_dict.get('tags', []), list) \
                    or len(template_dict.get('tags', [])) > self.MAX_TAGS_PER_CONFIG:
                logger.warning("导入模板default_parameters/tags不合法")
                return None

            # 创建模板对象
            template = StrategyTemplate(
                template_id=template_dict['template_id'],
                name=template_dict['name'],
                description=template_dict.get('description', ''),
                plugin_type=template_dict['plugin_type'],
                default_parameters=template_dict['default_parameters'],
                parameter_descriptions=template_dict.get('parameter_descriptions', {}),
                tags=template_dict.get('tags', []),
                category=template_dict.get('category', 'general'),
                # 保留原始时间;缺失记epoch标年龄未知,不洗白成新模板
                created_at=(datetime.fromisoformat(template_dict['created_at']) if template_dict.get('created_at') else datetime.min),
                updated_at=(datetime.fromisoformat(template_dict['updated_at']) if template_dict.get('updated_at') else datetime.min),
                is_builtin=False
            )
            
            # 保存模板
            if self.create_template(template):
                logger.info(f"从 {file_path} 导入模板: {template.name}")
                return template
            else:
                return None
            
        except Exception as e:
            logger.error(f"导入模板失败: {e}")
            return None

    # ===========================================
    # 策略分组和标签管理
    # ===========================================
    
    def _load_builtin_groups(self) -> None:
        """加载内置策略分组"""
        try:
            # 定义内置分组
            builtin_groups = [
                StrategyGroup(
                    group_id="trend",
                    name="趋势策略",
                    description="基于趋势跟踪的策略",
                    color="#3B82F6",  # 蓝色
                    icon="📈",
                    is_builtin=True
                ),
                StrategyGroup(
                    group_id="momentum",
                    name="动量策略",
                    description="基于价格动量的策略",
                    color="#8B5CF6",  # 紫色
                    icon="🚀",
                    is_builtin=True
                ),
                StrategyGroup(
                    group_id="reversion",
                    name="均值回归策略",
                    description="基于均值回归的策略",
                    color="#10B981",  # 绿色
                    icon="🔄",
                    is_builtin=True
                ),
                StrategyGroup(
                    group_id="intraday",
                    name="日内策略",
                    description="适合日内交易的策略",
                    color="#F59E0B",  # 橙色
                    icon="⏱️",
                    is_builtin=True
                ),
                StrategyGroup(
                    group_id="custom",
                    name="自定义策略",
                    description="用户自定义的策略",
                    color="#6B7280",  # 灰色
                    icon="⚙️",
                    is_builtin=True
                ),
                StrategyGroup(
                    group_id="favorite",
                    name="收藏策略",
                    description="用户收藏的策略",
                    color="#EF4444",  # 红色
                    icon="⭐",
                    is_builtin=True
                )
            ]
            
            # 加载内置分组
            for group in builtin_groups:
                self._strategy_groups[self._key(None, group.group_id)] = group
            
            logger.info(f"已加载 {len(builtin_groups)} 个内置策略分组")
            
        except Exception as e:
            logger.error(f"加载内置策略分组失败: {e}")
    
    def get_all_groups(self, owner_id: Optional[str] = None) -> List[StrategyGroup]:
        with self.__dict__.setdefault('_template_lock', threading.RLock()):
            return __import__('copy').deepcopy(
                [g for g in list(self._strategy_groups.values())
                 if self._visible(owner_id, g)])

    def get_group(self, group_id: str, owner_id: Optional[str] = None) -> Optional[StrategyGroup]:
        k = self._find_key(self._strategy_groups, group_id, owner_id, builtin_fallback=True)
        g = self._strategy_groups.get(k) if k is not None else None
        return __import__('copy').deepcopy(g) if g is not None and self._visible(owner_id, g) else None

    def create_group(self, group: StrategyGroup, owner_id: Optional[str] = None) -> bool:
        group = __import__('copy').deepcopy(group)
        with self.__dict__.setdefault('_template_lock', threading.RLock()):
            """创建新分组"""
            try:
                if not self._valid_id(group.group_id):
                    logger.warning(f"分组ID不合法: {group.group_id!r}")
                    return False
                _owner = owner_id if owner_id is not None else group.owner_id
                if self._key(_owner, group.group_id) in self._strategy_groups:
                    logger.warning(f"分组 {group.group_id} 已存在")
                    return False
                if owner_id is not None and sum(
                        1 for g in self._strategy_groups.values()
                        if getattr(g, 'owner_id', None) == owner_id) >= 100:
                    logger.warning(f"租户 {owner_id} 分组数已达上限100")
                    return False
                if owner_id is not None:
                    group.owner_id = owner_id
                    group.is_builtin = False
                if not self._item_within_cap(group, self.MAX_GROUP_BYTES):
                    logger.warning("分组单项字节超过上限")
                    return False
                self._strategy_groups[self._key(_owner, group.group_id)] = group
                if not self._persist_custom_templates_groups():
                    del self._strategy_groups[self._key(_owner, group.group_id)]
                    return False
                logger.info(f"创建策略分组: {group.name}")
                return True
            
            except Exception as e:
                logger.error(f"创建策略分组失败: {e}")
                return False
    
    def update_group(self, group_id: str, group: StrategyGroup, owner_id: Optional[str] = None) -> bool:
        group = __import__('copy').deepcopy(group)
        with self.__dict__.setdefault('_template_lock', threading.RLock()):
            """更新分组"""
            try:
                _k = self._find_key(self._strategy_groups, group_id, owner_id)
                if _k is None:
                    logger.warning(f"分组 {group_id} 不存在")
                    return False
            
                existing_group = self._strategy_groups[_k]
                if getattr(group, 'group_id', None) != group_id or (
                        getattr(group, 'owner_id', None) is not None
                        and group.owner_id != existing_group.owner_id):
                    logger.warning(f"分组身份不符拒绝更新: {group_id} vs {getattr(group,'group_id',None)!r}")
                    return False
                if existing_group.is_builtin or (owner_id is not None and existing_group.owner_id != owner_id):
                    logger.warning(f"不能修改内置/他人分组: {group_id}")
                    return False
                group.owner_id = existing_group.owner_id
                group.is_builtin = False
                if not self._item_within_cap(group, self.MAX_GROUP_BYTES):
                    logger.warning("分组单项字节超过上限")
                    return False
                self._strategy_groups[_k] = group
                if not self._persist_custom_templates_groups():
                    self._strategy_groups[_k] = existing_group
                    return False
                logger.info(f"更新策略分组: {group.name}")
                return True
            
            except Exception as e:
                logger.error(f"更新策略分组失败: {e}")
                return False
    
    def delete_group(self, group_id: str, owner_id: Optional[str] = None) -> bool:
        # 锁序 config->template(迭代102: 与assign持config查group一致防死锁;
        # 原只持template迭代改configs与并发add_tags丢更新)
        with self.__dict__.setdefault('_config_lock', threading.RLock()), \
                self.__dict__.setdefault('_template_lock', threading.RLock()):
            """删除分组"""
            try:
                _k = self._find_key(self._strategy_groups, group_id, owner_id)
                if _k is None:
                    logger.warning(f"分组 {group_id} 不存在")
                    return False
            
                group = self._strategy_groups[_k]
                if group.is_builtin or (owner_id is not None and group.owner_id != owner_id):
                    logger.warning(f"不能删除内置/他人分组: {group_id}")
                    return False
            
                # 将该分组下的策略移到默认分组(走统一持久化, 失败不删分组)
                _changes, _old_metas = [], []
                for _ck, config in self._strategy_configs.items():
                    if config.group == group_id and self._config_visible(owner_id, config) and _ck[0] == _k[0]:
                        _old_metas.append((_ck, config, dict(config.metadata)))
                        _nm = dict(config.metadata); _nm['group'] = 'default'
                        _changes.append((_ck, config, _nm))
                if not self._mutate_configs(_changes):
                    return False
                del self._strategy_groups[_k]
                if not self._persist_custom_templates_groups():
                    self._strategy_groups[_k] = group
                    # 配置分组回滚(尽力; 失败已在 _mutate_configs 内记日志)
                    self._mutate_configs(_old_metas)
                    return False
                logger.info(f"删除策略分组: {group_id}")
                return True
            
            except Exception as e:
                logger.error(f"删除策略分组失败: {e}")
                return False
    
    def _mutate_configs(self, changes) -> bool:
        """changes: [(key, config, new_metadata)] 原子改 metadata 并统一持久化。

        校验单项字节上限; 任一失败回滚全部内存 metadata 并返回 False。
        """
        import copy as _copy
        olds = []
        for _k, config, new_meta in changes:
            olds.append((_k, config, _copy.deepcopy(config.metadata),
                         config.updated_at))
            config.metadata = new_meta
            config.updated_at = datetime.now()
            if not self._config_within_cap(config):
                for _k2, cfg2, old_meta, old_ts in olds:
                    cfg2.metadata, cfg2.updated_at = old_meta, old_ts
                logger.warning("策略配置单项字节超过上限, 已回滚")
                return False
        if changes and not self._persist_strategy_configs(
                [(_k, cfg) for _k, cfg, _ in changes]):
            for _k2, cfg2, old_meta, old_ts in olds:
                cfg2.metadata, cfg2.updated_at = old_meta, old_ts
            return False
        return True

    def assign_strategy_to_group(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._assign_strategy_to_group_locked(*a, **kw)

    def _assign_strategy_to_group_locked(self, strategy_id: str, group_id: str, owner_id: Optional[str] = None) -> bool:
        """将策略分配到分组(持久化失败回滚并报失败)。"""
        try:
            _k = self._find_key(self._strategy_configs, strategy_id, owner_id)
            if _k is None:
                logger.warning(f"策略 {strategy_id} 不存在")
                return False
            _cfg = self._strategy_configs[_k]
            if self.get_group(group_id, owner_id=owner_id) is None:
                logger.warning(f"分组 {group_id} 不存在")
                return False
            if not self._config_visible(owner_id, _cfg):
                return False
            new_meta = dict(_cfg.metadata); new_meta['group'] = group_id
            if not self._mutate_configs([(_k, _cfg, new_meta)]):
                return False
            logger.info(f"将策略 {strategy_id} 分配到分组 {group_id}")
            return True
        except Exception as e:
            logger.error(f"分配策略到分组失败: {e}")
            return False

    def get_strategies_by_group(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._get_strategies_by_group_locked(*a, **kw)

    def _get_strategies_by_group_locked(self, group_id: str, owner_id: Optional[str] = None) -> List[StrategyConfig]:
        """获取指定分组下的所有策略"""
        return __import__('copy').deepcopy(
            [config for config in self._strategy_configs.values()
             if config.group == group_id and self._config_visible(owner_id, config)])

    def add_strategy_tags(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._add_strategy_tags_locked(*a, **kw)

    def _add_strategy_tags_locked(self, strategy_id: str, tags: List[str], owner_id: Optional[str] = None) -> bool:
        """为策略添加标签(tags 数量/长度上限, 持久化失败回滚)。"""
        try:
            _clean = self._clean_tags(tags)
            if _clean is None:
                logger.warning("tags 不合法或超过上限")
                return False
            _k = self._find_key(self._strategy_configs, strategy_id, owner_id)
            if _k is None:
                logger.warning(f"策略 {strategy_id} 不存在")
                return False
            _cfg = self._strategy_configs[_k]
            if not self._config_visible(owner_id, _cfg):
                return False
            merged = list(_cfg.tags)
            for t in _clean:
                if t not in merged:
                    merged.append(t)
            if len(merged) > self.MAX_TAGS_PER_CONFIG:
                logger.warning("策略 tags 总数超过上限")
                return False
            new_meta = dict(_cfg.metadata); new_meta['tags'] = merged
            if not self._mutate_configs([(_k, _cfg, new_meta)]):
                return False
            logger.info(f"为策略 {strategy_id} 添加标签: {_clean}")
            return True
        except Exception as e:
            logger.error(f"添加策略标签失败: {e}")
            return False

    def remove_strategy_tags(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._remove_strategy_tags_locked(*a, **kw)

    def _remove_strategy_tags_locked(self, strategy_id: str, tags: List[str], owner_id: Optional[str] = None) -> bool:
        """从策略移除标签(持久化失败回滚并报失败)。"""
        try:
            _clean = self._clean_tags(tags)
            if _clean is None:
                return False
            _k = self._find_key(self._strategy_configs, strategy_id, owner_id)
            if _k is None:
                logger.warning(f"策略 {strategy_id} 不存在")
                return False
            _cfg = self._strategy_configs[_k]
            if not self._config_visible(owner_id, _cfg):
                return False
            new_meta = dict(_cfg.metadata)
            new_meta['tags'] = [t for t in _cfg.tags if t not in _clean]
            if not self._mutate_configs([(_k, _cfg, new_meta)]):
                return False
            logger.info(f"从策略 {strategy_id} 移除标签: {_clean}")
            return True
        except Exception as e:
            logger.error(f"移除策略标签失败: {e}")
            return False

    def get_strategies_by_tags(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._get_strategies_by_tags_locked(*a, **kw)

    def _get_strategies_by_tags_locked(self, tags: List[str], match_all: bool = False, owner_id: Optional[str] = None) -> List[StrategyConfig]:
        """按标签获取策略(match_all=True 须全部命中)。"""
        if match_all:
            return __import__('copy').deepcopy(
                [config for config in self._strategy_configs.values()
                 if self._config_visible(owner_id, config) and all(tag in config.tags for tag in tags)])
        return __import__('copy').deepcopy(
            [config for config in self._strategy_configs.values()
             if self._config_visible(owner_id, config) and any(tag in config.tags for tag in tags)])

    def get_all_tags(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._get_all_tags_locked(*a, **kw)

    def _get_all_tags_locked(self, owner_id: Optional[str] = None) -> List[str]:
        """获取所有使用过的标签"""
        all_tags = set()
        for config in self._strategy_configs.values():
            if self._config_visible(owner_id, config):
                all_tags.update(config.tags)
        return sorted(list(all_tags))

    def get_tag_statistics(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._get_tag_statistics_locked(*a, **kw)

    def _get_tag_statistics_locked(self, owner_id: Optional[str] = None) -> Dict[str, int]:
        """获取标签使用统计"""
        tag_stats = {}
        for config in self._strategy_configs.values():
            if not self._config_visible(owner_id, config):
                continue
            for tag in config.tags:
                tag_stats[tag] = tag_stats.get(tag, 0) + 1
        return tag_stats

    def batch_update_strategy_group(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._batch_update_strategy_group_locked(*a, **kw)

    def _batch_update_strategy_group_locked(self, strategy_ids: List[str], group_id: str, owner_id: Optional[str] = None) -> int:
        """批量更新策略分组。返回更新数; -1=校验/持久化失败(全量回滚)。

        数量上限 MAX_BATCH_IDS, 超限整批拒绝不部分写入。
        """
        try:
            if (not isinstance(strategy_ids, (list, tuple))
                    or len(strategy_ids) > self.MAX_BATCH_IDS
                    or not all(isinstance(x, str) for x in strategy_ids)):
                logger.warning("batch strategy_ids 不合法或超过上限")
                return -1
            if self.get_group(group_id, owner_id=owner_id) is None:
                logger.warning(f"分组 {group_id} 不存在")
                return -1
            changes, seen = [], set()
            for strategy_id in strategy_ids:
                _k = self._find_key(self._strategy_configs, strategy_id, owner_id)
                if _k is None or _k in seen:
                    continue
                _cfg = self._strategy_configs[_k]
                if not self._config_visible(owner_id, _cfg):
                    continue
                seen.add(_k)
                new_meta = dict(_cfg.metadata); new_meta['group'] = group_id
                changes.append((_k, _cfg, new_meta))
            if not self._mutate_configs(changes):
                return -1
            logger.info(f"批量更新 {len(changes)} 个策略的分组为 {group_id}")
            return len(changes)
        except Exception as e:
            logger.error(f"批量更新策略分组失败: {e}")
            return -1

    def batch_add_strategy_tags(self, *a, **kw):
        with self.__dict__.setdefault('_config_lock', threading.RLock()):
            return self._batch_add_strategy_tags_locked(*a, **kw)

    def _batch_add_strategy_tags_locked(self, strategy_ids: List[str], tags: List[str], owner_id: Optional[str] = None) -> int:
        """批量为策略添加标签。返回更新数; -1=校验/持久化失败(全量回滚)。"""
        try:
            _clean = self._clean_tags(tags)
            if (_clean is None or not isinstance(strategy_ids, (list, tuple))
                    or len(strategy_ids) > self.MAX_BATCH_IDS
                    or not all(isinstance(x, str) for x in strategy_ids)):
                logger.warning("batch 参数不合法或超过上限")
                return -1
            changes, seen = [], set()
            for strategy_id in strategy_ids:
                _k = self._find_key(self._strategy_configs, strategy_id, owner_id)
                if _k is None or _k in seen:
                    continue
                _cfg = self._strategy_configs[_k]
                if not self._config_visible(owner_id, _cfg):
                    continue
                merged = list(_cfg.tags)
                for t in _clean:
                    if t not in merged:
                        merged.append(t)
                if len(merged) > self.MAX_TAGS_PER_CONFIG:
                    logger.warning("策略 tags 总数超过上限, 整批拒绝")
                    return -1
                seen.add(_k)
                new_meta = dict(_cfg.metadata); new_meta['tags'] = merged
                changes.append((_k, _cfg, new_meta))
            if not self._mutate_configs(changes):
                return -1
            logger.info(f"批量为 {len(changes)} 个策略添加标签: {_clean}")
            return len(changes)
        except Exception as e:
            logger.error(f"批量添加策略标签失败: {e}")
            return -1

    def _do_dispose(self) -> None:
        """清理资源"""
        try:
            # 取消所有运行中的任务
            _failed=[t for t in list(self._running_backtests.keys()) if self.cancel_backtest(t) is False]
            _failed += [t for t in list(self._running_optimizations.keys()) if self.cancel_optimization(t) is False]
            if _failed: raise RuntimeError(f"任务取消未确认: {_failed}")

            # 停止插件清理定时器
            if self._stop_plugin_cleanup_timer() is False: raise RuntimeError('插件清理定时器未真停')

            # 清理插件实例
            _destroy_failed=[]
            for plugin_id, plugin_info in list(self._strategy_plugins.items()):
                try:
                    if hasattr(plugin_info.plugin, 'destroy') and not __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(plugin_info.plugin.destroy(), none_ok=True):
                        raise RuntimeError('destroy receipt not ok')
                except Exception as e:
                    _destroy_failed.append(plugin_id); logger.error(f"调用插件销毁方法失败 {plugin_id}: {e}"); continue
                plugin_info.status = PluginStatus.DESTROYED
                del self._strategy_plugins[plugin_id]
            if _destroy_failed: raise RuntimeError(f"插件销毁未确认保留: {_destroy_failed}")

            super()._do_dispose()
            logger.info("Strategy service disposed")

        except Exception as e:
            logger.error(f"Failed to dispose strategy service: {e}")
            raise  # 释放失败上抛,基类不置终态可重试

    def _start_plugin_cleanup_timer(self) -> None:
        """启动插件清理定时器"""
        def cleanup_timer_func():
            while not self._cleanup_stop_event.is_set():
                try:
                    self._cleanup_idle_plugins()
                except Exception as e:
                    logger.error(f"插件清理定时器执行失败: {e}")
                finally:
                    # 等待指定的清理间隔
                    import time
                    self._cleanup_stop_event.wait(self._plugin_cleanup_interval)
        
        # 创建并启动后台线程
        self._cleanup_stop_event.clear()
        self._cleanup_timer = threading.Thread(target=cleanup_timer_func, daemon=True)
        self._cleanup_timer.start()
        logger.info(f"插件清理定时器已启动，清理间隔: {self._plugin_cleanup_interval}秒")

    def _stop_plugin_cleanup_timer(self) -> bool:
        """停止插件清理定时器;未真停返False。"""
        if not self._cleanup_timer: return True
        self._cleanup_stop_event.set()
        self._cleanup_timer.join(timeout=5)
        if self._cleanup_timer.is_alive():
            logger.error("插件清理定时器未真停"); return False
        self._cleanup_timer = None
        logger.info("插件清理定时器已停止"); return True

    def _update_plugin_last_used(self, plugin: IStrategyPlugin) -> None:
        """更新插件的最后使用时间"""
        try:
            current_time = datetime.now()
            # 遍历查找对应的PluginInfo对象
            for plugin_id, plugin_info in self._strategy_plugins.items():
                if plugin_info.plugin is plugin:
                    plugin_info.last_used_at = current_time
                    plugin_info.usage_count += 1
                    # 更新插件状态为IDLE
                    if plugin_info.status != PluginStatus.RUNNING:
                        plugin_info.status = PluginStatus.IDLE
                    break
        except Exception as e:
            logger.error(f"更新插件最后使用时间失败: {e}")
    
    def _cleanup_idle_plugins(self) -> None:
        """清理空闲的插件实例"""
        try:
            current_time = datetime.now()
            plugins_to_remove = []
            
            logger.debug(f"开始清理空闲插件，当前插件数量: {len(self._strategy_plugins)}")
            
            # 遍历所有插件，检查是否需要清理
            for plugin_id, plugin_info in self._strategy_plugins.items():
                if plugin_info.status == PluginStatus.RUNNING:
                    continue
                    
                # 检查是否超过空闲超时
                if plugin_info.last_used_at:
                    idle_time = current_time - plugin_info.last_used_at
                    if idle_time.total_seconds() > self._plugin_idle_timeout:
                        plugins_to_remove.append(plugin_id)
                        logger.debug(f"插件 {plugin_id} 已空闲 {idle_time.total_seconds():.2f}秒，超过阈值 {self._plugin_idle_timeout}秒，将被清理")
            
            # 清理超时的插件
            for plugin_id in plugins_to_remove:
                plugin_info = self._strategy_plugins[plugin_id]
                logger.info(f"清理空闲插件: {plugin_id}，状态: {plugin_info.status.value}，创建时间: {plugin_info.created_at}，最后使用时间: {plugin_info.last_used_at}")
                
                # 调用插件的销毁方法（如果有）
                _destroyed = True
                if hasattr(plugin_info.plugin, 'destroy'):
                    try:
                        _destroyed = __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(plugin_info.plugin.destroy(), none_ok=True)
                    except Exception as e:
                        _destroyed = False
                        logger.error(f"调用插件销毁方法失败 {plugin_id}: {e}")
                if not _destroyed:
                    logger.error(f"插件销毁未确认保留待清理: {plugin_id}")
                    continue
                plugin_info.status = PluginStatus.DESTROYED
                del self._strategy_plugins[plugin_id]
            
            if plugins_to_remove:
                logger.info(f"已清理 {len(plugins_to_remove)} 个空闲插件，剩余插件数量: {len(self._strategy_plugins)}")
            else:
                logger.debug("没有需要清理的空闲插件")
            
            # 同时清理实例池中的过期实例
            self._cleanup_instance_pool()
                
        except Exception as e:
            logger.error(f"清理空闲插件失败: {e}")

