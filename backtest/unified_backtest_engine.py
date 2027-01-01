
# 安全工具函数 - 自动生成
import hashlib
import math
import psutil
import time
import random
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed
from numba import jit, njit
import numba
from scipy.optimize import minimize
from scipy import stats
from enum import Enum
from dataclasses import dataclass, field
from typing import Optional, Dict, List, Any, Tuple, Union, Callable
import warnings
from datetime import datetime, timedelta
import numpy as np
import pandas as pd
from loguru import logger
from core.cost_model import DEFAULT_COST_MODEL, resolve_cost_model
from core import risk_metrics as _rm


try:
    from ..trading.trading_mode import ModeContext, TradingMode
except (ImportError, ValueError):
    from core.trading.trading_mode import ModeContext, TradingMode

try:
    from ..core.risk_manager import RiskManager
except (ImportError, ValueError):
    from core.risk_manager import RiskManager

def _is_repeat_string(value: Any) -> bool:
    """检测是否为重复字符串模式"""
    try:
        if not isinstance(value, str):
            return False
            
        # 如果字符串长度小于等于10，不是重复模式
        if len(value) <= 10:
            return False
        
        # 检查是否为基础字符串的重复模式
        for i in range(1, min(len(value), 20)):
            unit = value[:i]
            if len(value) % len(unit) == 0:
                repeated = unit * (len(value) // len(unit))
                if value == repeated:
                    logger.debug(f"检测到重复字符串模式: 单元='{unit}', 长度={i}, 重复次数={len(value) // i}")
                    return True
        
        return False
        
    except Exception as e:
        logger.debug(f"重复字符串检测失败: {e}")
        return False

def _clean_repeat_strings_dataframe(df: pd.DataFrame, context: str = "") -> pd.DataFrame:
    """清理DataFrame中的重复字符串"""
    try:
        cleaned_df = df.copy()
        repeat_count = 0
        
        for col in cleaned_df.columns:
            if cleaned_df[col].dtype == 'object':
                repeat_mask = cleaned_df[col].astype(str).apply(_is_repeat_string)
                if repeat_mask.any():
                    repeat_count += repeat_mask.sum()
                    cleaned_df.loc[repeat_mask, col] = np.nan
                    
                    # 记录检测到的重复字符串
                    repeat_strings = cleaned_df.loc[repeat_mask, col].unique()
                    logger.warning(f"{context}列{col}检测到{repeat_count}个重复字符串: {[s[:20]+'...' if len(str(s))>20 else s for s in repeat_strings[:3]]}")
        
        if repeat_count > 0:
            logger.info(f"{context}DataFrame清理完成: 共清理{repeat_count}个重复字符串")
        else:
            logger.debug(f"{context}DataFrame无需清理: 未检测到重复字符串")
            
        return cleaned_df
        
    except Exception as e:
        logger.error(f"{context}DataFrame字符串清理失败: {e}")
        return df

def safe_divide(numerator, denominator, default=0.0):
    """安全除法，避免除零错误"""
    try:
        if denominator == 0 or pd.isna(denominator):
            return default
        return numerator / denominator
    except (TypeError, ValueError) as e:
        logger.error(f'安全除法失败: {e}')
        return default


def safe_array_access(array, index, default=None):
    """安全数组访问，避免索引越界"""
    try:
        if not array or index < 0 or index >= len(array):
            return default
        return array[index]
    except (TypeError, IndexError) as e:
        logger.error(f'安全数组访问失败: {e}')
        return default


def safe_query_result(result, default=None):
    """安全查询结果处理"""
    if result is None or (hasattr(result, '__len__') and len(result) == 0):
        logger.warning('查询结果为空或无效')
        return default
    return result


#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
统一回测引擎 - FactorWeave-Quant 系统核心回测模块

整合了所有回测功能：
1. 修复版基础回测（修复了15个关键bug）
2. 专业级风险指标计算
3. 组合回测功能
4. 压力测试和蒙特卡洛模拟
5. 性能优化和并行计算

对标专业量化软件标准
"""

# 配置日志
# Loguru配置在core.loguru_config中统一管理


class BacktestLevel(Enum):
    """回测级别"""
    BASIC = "basic"                      # 基础级别
    PROFESSIONAL = "professional"        # 专业级别
    INSTITUTIONAL = "institutional"      # 机构级别
    INVESTMENT_BANK = "investment_bank"  # 投行级别


class RiskManagementLevel(Enum):
    """风险管理级别"""
    BASIC = "basic"
    STANDARD = "standard"
    ADVANCED = "advanced"
    PROFESSIONAL = "professional"


EXECUTION_MODELS = ('fixed', 'vwap', 'typical_price', 'random')


def _coerce_enum_level(value, enum_cls, name):
    """级别归一:枚举或其值字符串;拼错拒绝,不得静默升最高档。"""
    if isinstance(value, enum_cls):
        return value
    if isinstance(value, str):
        try:
            return enum_cls(value.strip().lower())
        except ValueError:
            pass
    raise ValueError(
        f"{name} must be one of {[e.value for e in enum_cls]}: {value!r}")


def _validate_execution_model(value):
    if value not in EXECUTION_MODELS:
        raise ValueError(
            f"execution_model must be fixed/typical_price/vwap/random: {value!r}")
    return value


@dataclass
class UnifiedRiskMetrics:
    """统一风险指标数据类"""
    # 基础收益指标
    total_return: Optional[float] = None
    annualized_return: Optional[float] = None
    volatility: Optional[float] = None

    # 风险调整收益指标
    sharpe_ratio: Optional[float] = None
    sortino_ratio: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    calmar_ratio: Optional[float] = None
    omega_ratio: Optional[float] = None

    # 风险指标
    max_drawdown: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    max_drawdown_duration: Optional[int] = None
    var_95: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    var_99: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    cvar_95: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    cvar_99: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测

    # 高阶矩
    skewness: Optional[float] = None
    kurtosis: Optional[float] = None

    # 相对指标
    beta: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    alpha: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    tracking_error: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    information_ratio: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    treynor_ratio: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    benchmark_return: Optional[float] = None
    excess_return: Optional[float] = None

    # 下行风险指标
    downside_deviation: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    upside_capture: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测
    downside_capture: Optional[float] = None  # None=未计算/无基准,不零填充冒充实测

    # 尾部风险指标
    tail_ratio: Optional[float] = None
    common_sense_ratio: Optional[float] = None

    # 交易统计
    win_rate: Optional[float] = None
    profit_factor: Optional[float] = None
    recovery_factor: Optional[float] = None

    metrics_status: str = 'unevaluated'
    metrics_error: Optional[str] = None
    # 计算时间戳
    calculation_time: datetime = field(default_factory=datetime.now)


class UnifiedBacktestEngine:
    """
    统一回测引擎
    整合了所有回测功能，对标专业量化软件
    """

    def __init__(self,
                 backtest_level: BacktestLevel = BacktestLevel.PROFESSIONAL,
                 mode_context: Optional[ModeContext] = None,
                 risk_management_level: RiskManagementLevel = RiskManagementLevel.PROFESSIONAL,
                 use_vectorized_engine: bool = False,
                 auto_select_engine: bool = True,
                 execution_model: str = 'fixed',
                 enforce_risk_limits: bool = True,
                 signal_semantics: str = 'state',
                 pending_expiry_bars: int = 5,
                 max_participation_rate: Optional[float] = None):
        """
        初始化统一回测引擎

        Args:
            backtest_level: 回测级别
            risk_management_level: 风险管理级别
            use_vectorized_engine: 是否使用向量化引擎。默认 False:
                向量化 JIT 核没有 RiskManager 状态(回撤/pending 复检/
                event 过期), 默认走标准引擎保证风控真执行; 向量化只在
                调用方显式 enforce_risk_limits=False 时启用并在结果中
                降级标注, 不再静默绕过风控换速度。
            auto_select_engine: 是否自动选择最优引擎
            execution_model: 成交模型 ('fixed', 'typical_price'/'vwap'(旧名),
                'random')
            enforce_risk_limits: 执行 RiskManager 最大总仓/单股/回撤限制
                (开仓金额按上限缩仓并标注); False 为调用方显式关闭,
                结果 risk_enforcement='disabled_by_caller'。
            signal_semantics: 'state'(持续状态意图, 默认兼容旧行为) 或
                'event'(一次性事件, 被风控/门控拒绝进 pending 并过期)。
            pending_expiry_bars: event 型 pending 最多顺延的执行 bar 数。
            max_participation_rate: 成交量参与率上限 (0,1]; None 时
                typical_price 模型默认 0.10, 其他模型不设限。
        """
        if signal_semantics not in ('state', 'event'):
            raise ValueError(
                f"signal_semantics must be state/event: {signal_semantics!r}")
        if isinstance(pending_expiry_bars, bool) or \
                int(pending_expiry_bars) != pending_expiry_bars or \
                pending_expiry_bars <= 0:
            raise ValueError(
                f"pending_expiry_bars must be positive int: "
                f"{pending_expiry_bars!r}")
        if max_participation_rate is not None and not (
                0.0 < float(max_participation_rate) <= 1.0):
            raise ValueError(
                f"max_participation_rate must be in (0,1]: "
                f"{max_participation_rate!r}")
        # 构造时枚举/白名单校验:拼错级别此前落 else 升最高档,
        # execution_model 拼错此前到运行期才暴露/被当 fixed。
        backtest_level = _coerce_enum_level(
            backtest_level, BacktestLevel, 'backtest_level')
        risk_management_level = _coerce_enum_level(
            risk_management_level, RiskManagementLevel, 'risk_management_level')
        execution_model = _validate_execution_model(execution_model)
        self.backtest_level = backtest_level
        self.risk_management_level = risk_management_level
        from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
        if not _ivb(enforce_risk_limits):
            raise ValueError(f'enforce_risk_limits须布尔: {enforce_risk_limits!r}')
        self.use_vectorized_engine = _sb(use_vectorized_engine)
        self.auto_select_engine = _sb(auto_select_engine)
        self._execution_model = execution_model
        self.enforce_risk_limits = _sb(enforce_risk_limits)
        self.signal_semantics = signal_semantics
        self.pending_expiry_bars = int(pending_expiry_bars)
        self.max_participation_rate = max_participation_rate
        # per-run resolved settings (run_backtest overrides)
        self._signal_semantics = signal_semantics
        self._pending_expiry_bars = int(pending_expiry_bars)
        self._enforce_risk_limits = _sb(enforce_risk_limits)
        self._max_participation_rate = max_participation_rate
        self._risk_stats = {}
        self.logger = logger

        # 模式上下文
        self.mode_context = mode_context
        if mode_context:
            self.logger.info(f"回测引擎初始化：mode={mode_context.mode.value}")
        else:
            self.logger.info("回测引擎初始化：mode=BACKTEST (default)")

        # 成交模型缓存（避免循环内 getattr 调用）
        self._execution_model_cached = execution_model

        # 根据级别配置参数
        self._configure_settings()

        # 初始化风险管理器: 失败 fail-closed(拒绝开仓并标注),
        # 绝不静默跳过风控继续开仓。
        self.risk_manager = None
        self._risk_init_failed = False
        self._risk_init_error = None
        try:
            _rmgr = RiskManager()
            if _rmgr.initialize() is False:
                raise RuntimeError("RiskManager.initialize() returned False")
            self.risk_manager = _rmgr
            self.logger.info("风险管理器初始化成功")
        except Exception as e:
            self.logger.error(
                f"风险管理器初始化失败, 风控 fail-closed(拒绝开仓): {e}")
            self.risk_manager = None
            self._risk_init_failed = True
            self._risk_init_error = str(e)

        # 初始化所有优化引擎
        self.vectorized_engine = None

        if self.use_vectorized_engine:
            try:
                from backtest.backtest_optimizer import (
                    VectorizedBacktestEngine,
                    BacktestOptimizationLevel
                )
                optimization_level = BacktestOptimizationLevel.PROFESSIONAL

                # 初始化向量化引擎
                self.vectorized_engine = VectorizedBacktestEngine(optimization_level)
                self.logger.info("向量化引擎初始化成功")

                from core.jit_warmup import warmup_all_jit_functions
                warmup_all_jit_functions()

            except ImportError as e:
                self.logger.warning(f"优化引擎导入失败，将使用标准引擎: {e}")
                self.use_vectorized_engine = False
            except Exception as e:
                self.logger.error(f"优化引擎初始化失败，将使用标准引擎: {e}")
                self.use_vectorized_engine = False

        # 初始化数据验证器
        self.data_validator = None
        self._validator_error = None
        try:
            from backtest.backtest_validator import ProfessionalBacktestValidator, BacktestValidationLevel
            validation_level = BacktestValidationLevel.PROFESSIONAL
            self.data_validator = ProfessionalBacktestValidator(validation_level)
            self.logger.info("数据验证器初始化成功")
        except ImportError as e:
            self._validator_error = f"数据验证器导入失败: {e}"
            self.logger.warning(self._validator_error)
        except Exception as e:
            self._validator_error = f"数据验证器初始化失败: {e}"
            self.logger.error(self._validator_error)

        # 初始化结果存储
        self.results = None
        self.trades = []
        self.metrics = None

    def _configure_settings(self):
        """根据级别配置设置"""
        if self.backtest_level == BacktestLevel.BASIC:
            self.precision_level = 4
            self.risk_metrics_count = 10
            self.enable_parallel = False
        elif self.backtest_level == BacktestLevel.PROFESSIONAL:
            self.precision_level = 6
            self.risk_metrics_count = 15
            self.enable_parallel = True
        elif self.backtest_level == BacktestLevel.INSTITUTIONAL:
            self.precision_level = 8
            self.risk_metrics_count = 20
            self.enable_parallel = True
        elif self.backtest_level == BacktestLevel.INVESTMENT_BANK:
            self.precision_level = 10
            self.risk_metrics_count = 25
            self.enable_parallel = True
        else:
            raise ValueError(f'未知 backtest_level: {self.backtest_level!r}')

    def run_backtest(self, *args, **kwargs):
        import threading as _th
        _lock = self.__dict__.setdefault('_run_lock', _th.Lock())
        if not _lock.acquire(blocking=False):
            raise RuntimeError('同实例回测并发运行拒绝,per-run状态不得串扰')
        try:
            return self._run_backtest_impl(*args, **kwargs)
        finally:
            _lock.release()

    def _run_backtest_impl(self,
                     data: pd.DataFrame,
                     signal_col: str = 'signal',
                     price_col: str = 'close',
                     initial_capital: float = 100000,
                     position_size: float = 1.0,
                     commission_pct: float = None,
                     slippage_pct: float = None,
                     min_commission: float = None,
                     stop_loss_pct: Optional[float] = None,
                     take_profit_pct: Optional[float] = None,
                     max_holding_periods: Optional[int] = None,
                     enable_compound: bool = True,
                     benchmark_data: Optional[pd.DataFrame] = None,
                     execution_model: str = 'fixed',
                     progress_callback=None,
                     mode_context: Optional[ModeContext] = None,
                     stamp_tax_pct: float = None,
                     transfer_fee_pct: float = None,
                     allow_short: bool = None,
                     cost_model=None,
                     signal_semantics: str = None,
                     pending_expiry_bars: int = None,
                     enforce_risk_limits: bool = None,
                     max_participation_rate: float = None) -> Dict[str, Any]:
        """
        运行统一回测

        Args:
            data: 包含价格和信号数据的 DataFrame
            signal_col: 信号列名
            price_col: 价格列名
            initial_capital: 初始资金
            position_size: 仓位大小
            commission_pct: 手续费比例
            slippage_pct: 滑点比例
            min_commission: 最小手续费
            stop_loss_pct: 止损比例
            take_profit_pct: 止盈比例
            max_holding_periods: 最大持有期
            enable_compound: 是否启用复利
            benchmark_data: 基准数据
            execution_model: 成交模型 ('fixed', 'typical_price'/'vwap'(旧名),
                'random'); 'vwap' 是无日内量价数据的典型价近似, 不是真 VWAP。
            progress_callback: 进度回调函数，签名：callback(bar_index, total_bars, current_result)
            mode_context: 交易模式上下文（可选）
            signal_semantics: 'state'/'event', None 用引擎默认('state' 兼容)。
                event 型信号被风控/涨跌停/停牌/T+1 拒绝时进 pending,
                pending_expiry_bars 个执行 bar 内重试, 过期作废。
            enforce_risk_limits: None 用引擎默认(True)。True 时开仓执行
                RiskManager 最大总仓/单股(缩仓到上限)与回撤(拒绝开仓),
                RiskManager 不可用则 fail-closed 拒绝开仓。
            max_participation_rate: 量参与率上限; None 时 typical_price
                模型默认 0.10, 其他模型不限。

        Returns:
            包含回测结果的 Dict
        """
        # One CostModel for both paths (previously the vectorized path never
        # received stamp tax / min commission, so its stamp tax was 0).
        # Q12: position_size is a fraction of capital, not leverage.
        if getattr(self, '_disposed', False):
            raise RuntimeError("回测引擎已dispose,拒绝复活运行")
        import math as _math
        if isinstance(position_size,bool) or isinstance(initial_capital,bool):
            raise ValueError("position_size/initial_capital must not be bool")
        if not _math.isfinite(float(position_size)) or \
                not (0.0 < float(position_size) <= 1.0):
            raise ValueError(
                f"position_size must be in (0, 1]: {position_size!r}")
        if not _math.isfinite(float(initial_capital)) or initial_capital <= 0:
            raise ValueError(
                f"initial_capital must be finite > 0: {initial_capital!r}")
        _validate_execution_model(execution_model)
        _semantics = signal_semantics or getattr(
            self, 'signal_semantics', 'state')
        if _semantics not in ('state', 'event'):
            raise ValueError(
                f"signal_semantics must be state/event: {_semantics!r}")
        _expiry = (pending_expiry_bars if pending_expiry_bars is not None
                   else getattr(self, 'pending_expiry_bars', 5))
        if isinstance(_expiry, bool) or int(_expiry) != _expiry or _expiry <= 0:
            raise ValueError(
                f"pending_expiry_bars must be positive int: {_expiry!r}")
        _enforce = (enforce_risk_limits if enforce_risk_limits is not None
                    else getattr(self, 'enforce_risk_limits', True))
        _participation = (max_participation_rate
                          if max_participation_rate is not None
                          else getattr(self, 'max_participation_rate', None))
        if _participation is None and execution_model in (
                'vwap', 'typical_price'):
            _participation = 0.10
        if _participation is not None and (
                isinstance(_participation, bool)
                or not _math.isfinite(float(_participation))
                or not (0.0 < float(_participation) <= 1.0)):
            raise ValueError(
                f"max_participation_rate must be in (0,1]: "
                f"{_participation!r}")
        from core.bool_parsing import strict_bool as _sb
        enable_compound = _sb(enable_compound)
        self._signal_semantics = _semantics
        self._pending_expiry_bars = int(_expiry)
        self._enforce_risk_limits = _sb(_enforce)
        self._max_participation_rate = (
            float(_participation) if _participation is not None else None)
        self._volume_unknown = False
        self._risk_stats = {
            'risk_checks': 0, 'risk_blocked_opens': 0,
            'risk_capped_opens': 0, 'fail_closed_blocks': 0,
            'pending_set': 0, 'pending_expired': 0,
            'participation_capped_fills': 0, 'partial_closes': 0,
        }
        for _n,_v in (('stop_loss_pct',stop_loss_pct),('take_profit_pct',take_profit_pct)):
            if _v is not None and (isinstance(_v,bool) or not _math.isfinite(float(_v)) or float(_v)<=0):
                raise ValueError(f"{_n} must be >0 or None: {_v!r}")
        if max_holding_periods is not None and (isinstance(max_holding_periods,bool) or int(max_holding_periods)!=max_holding_periods or max_holding_periods<=0):
            raise ValueError(f"max_holding_periods must be positive int or None: {max_holding_periods!r}")
        cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
            slippage_pct=slippage_pct, min_commission=min_commission,
            stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
            allow_short=allow_short)
        self._backtest_warnings = [
            "成交时点: 信号于t日收盘形成、t+1日收盘成交; 止损/止盈仅按收盘价判定"]
        # R3: 整手按板块推导 (科创200/1、北交100/1), 显式 cost_model 优先。
        if cost_model is None:
            try:
                from core.cost_model import lot_for_code as _lot_for_code
                _code = None
                for _col in ('symbol', 'code', 'stock_code', 'ts_code'):
                    if _col in data.columns and len(data):
                        _code = str(data[_col].iloc[0]); break
                if _code:
                    _ls, _lst = _lot_for_code(_code)
                    if (_ls, _lst) != (cm.lot_size, cm.effective_lot_step):
                        cm = cm.with_overrides(lot_size=_ls, lot_step=_lst)
            except Exception as _lot_err:
                self._backtest_warnings.append(
                    f"整手推导失败, 使用默认整手{cm.lot_size}股(科创/北交所可能不准): {_lot_err}")
        self.cost_model = cm
        # R3: adjusted prices distort lot/min-commission/notional; label it.
        self._adj_warning = None
        if execution_model in ('vwap', 'typical_price'):
            self._backtest_warnings.append(
                "typical_price 模型: 无日内量价数据, 用前日高低+基准价的"
                "典型价近似(非真VWAP); 折价取不利侧+全额滑点, "
                f"参与率上限={self._max_participation_rate}")
        if not self._enforce_risk_limits:
            self._backtest_warnings.append(
                "风控已被调用方显式关闭(enforce_risk_limits=False): "
                "RiskManager 最大总仓/单股/回撤限制未执行")
        elif getattr(self, 'risk_manager', None) is None:
            self._backtest_warnings.append(
                "RiskManager 不可用(初始化失败): fail-closed, "
                "拒绝一切开仓(不静默跳过风控)")
        try:
            _adjs = ({str(x).lower() for x in data['adj_type'].dropna().unique()}
                     if 'adj_type' in data.columns else set())
            if _adjs - {'none', ''}:
                self._adj_warning = f"复权价回测({_adjs}): 整手/最低佣金/名义金额为近似"
            else:
                self._adj_warning = ("原始价回测: 除权除息公司行为未入账"
                                     "(送转/现金分红), 跨除权日权益不准确")
            self._backtest_warnings.append(self._adj_warning)
            _has_code = any(
                _c in data.columns and len(data) and
                str(data[_c].iloc[0]).strip() not in ('', 'nan', 'None')
                for _c in ('symbol', 'code', 'stock_code', 'ts_code'))
            if not _has_code:
                self._backtest_warnings.append(
                    "数据无股票代码: 按主板10%涨跌停/100股整手假设")
            if 'is_st' not in data.columns:
                self._backtest_warnings.append(
                    "数据无is_st列: 按非ST涨跌停假设, ST标的判定不可用")
        except Exception as _warn_err:
            self._backtest_warnings.append(
                f"复权/代码/is_st假设标注生成失败, 假设未知: {_warn_err}")
        try:
            engine_type = "向量化引擎" if self.use_vectorized_engine and self.vectorized_engine else "标准引擎"
            self.logger.info(f"开始统一回测，级别：{self.backtest_level.value}，引擎：{engine_type}，成交模型：{execution_model}")

            t_start = time.perf_counter()
            self.logger.info(f"[回测] 开始 | 数据={len(data)}行×{len(data.columns)}列 | 策略={signal_col}")

            self._execution_model = execution_model
            self._execution_model_cached = execution_model
            
            # 使用传入的 mode_context 或实例的 mode_context
            mode_context = mode_context or self.mode_context
            if mode_context:
                self.logger.info(f"使用模式上下文：{mode_context.mode.value}")
                # 根据模式调整配置
                if mode_context.mode.is_real_trading:
                    self.logger.info("实盘模式：使用实时数据，性能敏感")
                elif mode_context.mode.is_live:
                    self.logger.info("模拟模式：使用实时数据，不实际下单")
                elif mode_context.mode.is_backtest:
                    self.logger.info("回测模式：使用历史数据，完整计算")

            # 数据预处理和验证
            processed_data = self._preprocess_and_validate_data(
                data, signal_col, price_col)

            # 获取预处理后的数据长度（用于进度回调）
            total_bars = len(processed_data)

            # 【新增】开始进度回调
            if progress_callback and callable(progress_callback):
                try:
                    progress_callback(0, total_bars, {"status": "starting"})
                except Exception as e:
                    self.logger.debug(f"开始进度回调失败：{e}")

            if processed_data.empty:
                raise ValueError("预处理后数据为空, 拒绝回测(不返回伪空结果)")

            # 智能选择回测引擎
            selected_engine = self._select_optimal_engine(
                processed_data, stop_loss_pct, take_profit_pct, max_holding_periods
            )
            # Q10/Q11: the vectorized core implements neither
            # execution_model (vwap/random) nor enable_compound=False;
            # silently ignoring them fabricated fixed-price compounding
            # results. Route those requests to the standard engine.
            if selected_engine == "vectorized" and (
                    execution_model != 'fixed' or not enable_compound):
                self.logger.warning(
                    f"向量化引擎不支持 execution_model={execution_model} / "
                    f"enable_compound={enable_compound}, 改用标准引擎(不静默忽略)")
                selected_engine = "standard"
            # 风控/语义降级路由: 向量化 JIT 核无 RiskManager 状态
            # (回撤峰值、pending 执行日复检、event 过期、参与率),
            # 风控开启或 event 语义时改标准引擎, 不静默绕过。
            if selected_engine == "vectorized" and (
                    self._enforce_risk_limits
                    or self._signal_semantics == 'event'
                    or self._max_participation_rate is not None):
                _why = ("enforce_risk_limits=True" if self._enforce_risk_limits
                        else f"signal_semantics={self._signal_semantics}"
                        f"/participation={self._max_participation_rate}")
                self.logger.warning(
                    f"向量化核不执行 RiskManager/event pending/参与率"
                    f"({_why}), 改用标准引擎(降级标注, 不绕风控)")
                self._backtest_warnings.append(
                    "已请求向量化引擎但因风控/event语义/参与率改标准引擎: "
                    "向量化核无 RiskManager 状态")
                selected_engine = "standard"
            if selected_engine == "vectorized" and signal_col in processed_data.columns:
                try:
                    _vals = set(processed_data[signal_col].dropna().unique().tolist())
                except Exception:
                    _vals = set()
                if not _vals.issubset({-1, 0, 1, -1.0, 0.0, 1.0}):
                    self.logger.warning("分数/部分仓位信号向量化核不支持,改标准引擎")
                    self._backtest_warnings.append("分数信号改标准引擎: 向量化核只认-1/0/1")
                    selected_engine = "standard"
            self._engine_used = selected_engine

            if selected_engine == "vectorized":
                # 使用向量化引擎（JIT极速）
                self.logger.info("选择向量化引擎执行回测")
                results = self._run_vectorized_backtest(
                    processed_data, signal_col, price_col, initial_capital,
                    position_size, cm.commission_pct, cm.slippage_pct,
                    cm.min_commission, stop_loss_pct, take_profit_pct,
                    max_holding_periods, cost_model=cm
                )
            else:
                # 使用标准引擎（支持止损/止盈/持有期）
                self.logger.info("选择标准引擎执行回测")
                results = self._run_core_backtest(
                    processed_data, signal_col, price_col, initial_capital,
                    position_size, cm.commission_pct, cm.slippage_pct,
                    cm.min_commission, stop_loss_pct, take_profit_pct,
                    max_holding_periods, enable_compound, cost_model=cm
                )

            # 保存结果 first: trade statistics read self.results for
            # recovery_factor; computing metrics first used the PREVIOUS run.
            self.results = results
            self.metrics = self._calculate_unified_risk_metrics(
                results, benchmark_data
            )

            self.logger.info(f"回测完成，总交易次数: {len(self.trades)}")

            # 构建包含完整指标的结果字典
            equity_curve = None
            if isinstance(results, pd.Series):
                equity_curve = results
            elif isinstance(results, pd.DataFrame):
                # 'equity' is mark-to-market; standard-engine 'capital'
                # is residual cash when a position is open. Prefer equity.
                if 'equity' in results.columns:
                    equity_curve = results['equity']
                elif 'capital' in results.columns:
                    equity_curve = results['capital']
            
            result_dict = {
                'equity_curve': equity_curve.copy() if equity_curve is not None else None,
                'trades': [__import__('copy').deepcopy(t) if isinstance(t,dict) else t for t in self.trades],
                # round-trip口径(迭代109:此前total含开仓行+切片虚高,
                # 与win_rate分母不一致)
                'total_trades': len({(_t.get('trade_id') if isinstance(_t, dict)
                                       and _t.get('trade_id') is not None
                                       else ('row', _i))
                                      for _i, _t in enumerate(self.trades)}),
                'closed_trades': len({(_t.get('trade_id') if _t.get('trade_id') is not None
                                        else ('row', _i))
                                       for _i, _t in enumerate(self.trades)
                                       if isinstance(_t, dict) and _t.get('exit_date')
                                       and not _t.get('partial_close')}),
                'open_trades': len({(_t.get('trade_id') if isinstance(_t, dict)
                                      and _t.get('trade_id') is not None
                                      else ('row', _i))
                                     for _i, _t in enumerate(self.trades)}) - len(
                    {(_t.get('trade_id') if _t.get('trade_id') is not None
                      else ('row', _i))
                     for _i, _t in enumerate(self.trades)
                     if isinstance(_t, dict) and _t.get('exit_date')
                     and not _t.get('partial_close')}),
                'final_equity': equity_curve.iloc[-1] if equity_curve is not None and len(equity_curve) > 0 else initial_capital,
                'win_rate': self.metrics.win_rate if self.metrics is not None else None,
                'max_drawdown': self.metrics.max_drawdown if self.metrics is not None else None,
                'profit_factor': self.metrics.profit_factor if self.metrics is not None else None,
                'cost_model': cm.to_dict(),
                'costs_included': True,
                'warnings': list(getattr(self, '_backtest_warnings', [])),
                'adjustment_warning': getattr(self, '_adj_warning', None),
                'execution_timing': 'signal_t_close_execute_t_plus_1_close',
                'engine_used': getattr(self, '_engine_used', 'standard'),
                'position_semantics': (
                    getattr(results, 'attrs', {}).get('position_semantics')
                    or ('all_in_all_out'
                        if getattr(self, '_engine_used', 'standard') != 'standard'
                        else 'partial_closes_supported')),
                't_plus_1_day_semantics': getattr(
                    results, 'attrs', {}).get('t_plus_1_day_semantics'),
                'execution_model': execution_model,
                'execution_model_label': (
                    'typical_price_model (legacy alias vwap, '
                    'not volume-weighted)'
                    if execution_model in ('vwap', 'typical_price')
                    else execution_model),
                'signal_semantics': self._signal_semantics,
                'pending_expiry_bars': (
                    self._pending_expiry_bars
                    if self._signal_semantics == 'event' else None),
                'risk_enforcement': (
                    'disabled_by_caller' if not self._enforce_risk_limits
                    else 'fail_closed_risk_manager_unavailable'
                    if getattr(self, 'risk_manager', None) is None
                    else 'full'),
                'risk_limits': (
                    {'max_position_size': getattr(
                        self.risk_manager, 'max_position_size', None),
                     'max_single_position': getattr(
                        self.risk_manager, 'max_single_position', None),
                     'max_drawdown': getattr(
                        self.risk_manager, 'max_drawdown', None)}
                    if getattr(self, 'risk_manager', None) is not None
                    else None),
                'position_size_requested': float(position_size),
                'risk_stats': dict(getattr(self, '_risk_stats', {})),
                'max_participation_rate': self._max_participation_rate,
                'participation_enforced': (
                    self._max_participation_rate is not None
                    and getattr(self, '_engine_used', 'standard')
                    == 'standard'
                    and not getattr(self, '_volume_unknown', False)),
            }
            
            # 添加风险指标到结果中
            if self.metrics is not None:
                # 将dataclass转换为字典
                from dataclasses import asdict
                metrics_dict = asdict(self.metrics)
                result_dict.update(metrics_dict)
                if getattr(self.metrics, 'metrics_status', 'ok') != 'ok':
                    result_dict['degraded'] = True
                    result_dict['warnings'] = list(result_dict.get('warnings') or []) + [
                        f"risk metrics failed: {self.metrics.metrics_error}"]
            
            # 如果有性能摘要，也添加到结果中
            try:
                performance_summary = self.get_metrics_summary()
                if performance_summary:
                    result_dict.update(performance_summary)
            except Exception as e:
                logger.warning(f"获取性能摘要失败: {e}")
            
            # 【新增】完成进度回调
            if progress_callback and callable(progress_callback):
                try:
                    progress_callback(total_bars, total_bars, result_dict)
                except Exception as e:
                    self.logger.debug(f"完成进度回调失败：{e}")
            
            # 返回统一格式的结果 - 为了兼容性，直接返回包含完整指标的字典
            return result_dict

        except Exception as e:
            import traceback
            error_traceback = traceback.format_exc()
            self.logger.error(f"回测失败：{e}")
            self.logger.error(f"详细错误堆栈：{error_traceback}")
            # 【新增】失败进度回调
            if progress_callback and callable(progress_callback):
                try:
                    progress_callback(0, total_bars if 'total_bars' in locals() else 0, {"status": "error", "error": str(e)})
                except Exception as cb_err:
                    self.logger.debug(f"错误进度回调失败：{cb_err}")
            raise

    def _preprocess_and_validate_data(self, data: pd.DataFrame,
                                      signal_col: str, price_col: str) -> pd.DataFrame:
        """数据预处理和验证"""
        # 复制数据
        processed_data = data.copy()

        t_preprocess_start = time.perf_counter()

        # 专业数据验证器 fail-closed: 不可用/异常/形态异常一律拒绝,
        # 不静默跳过校验产脏净值
        if self.data_validator is None:
            raise ValueError(
                "数据验证器不可用, 拒绝未校验回测: "
                f"{getattr(self, '_validator_error', None) or '未初始化'}")
        try:
            _code = None
            for _col in ('symbol', 'code', 'stock_code', 'ts_code'):
                if _col in processed_data.columns and len(processed_data):
                    _code = str(processed_data[_col].iloc[0]); break
            validation_result = self.data_validator.validate_backtest_data(
                processed_data, signal_col, stock_code=_code
            )
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"数据验证器执行失败, 拒绝回测: {e}") from e
        if getattr(validation_result, 'is_valid', None) is not True:
            raise ValueError(
                f"数据验证失败: {getattr(validation_result, 'errors', validation_result)}")
        self.logger.info("数据验证通过")

        # 数据预处理（使用修复版的预处理逻辑）
        processed_data = self._kdata_preprocess(
            processed_data, context="统一回测引擎")

        # 确保日期索引
        self._ensure_datetime_index(processed_data)

        # duplicate dates / multi-symbol panel silently corrupt single-stock engine
        if processed_data.index.duplicated().any():
            raise ValueError("duplicate index dates in backtest data")
        for _c in ('symbol','code','stock_code','ts_code'):
            if _c in processed_data.columns and processed_data[_c].nunique(dropna=True)>1:
                raise ValueError(f"multi-symbol panel ({_c}) fed to single-stock engine")
        processed_data = self._validate_data(processed_data, signal_col, price_col)

        t_preprocess = time.perf_counter() - t_preprocess_start
        self.logger.info(f"[预处理] 完成 | 耗时={t_preprocess:.4f}s | 处理后形状={processed_data.shape}")
        return processed_data

    def _select_optimal_engine(self, data: pd.DataFrame, stop_loss_pct: Optional[float],
                               take_profit_pct: Optional[float], max_holding_periods: Optional[int]) -> str:
        """
        智能选择最优回测引擎

        始终使用向量化引擎（JIT极速），并根据是否需要风控功能
        自动选择对应的回测方法：
        - 需要高级功能（止损/止盈/持有期）：使用带风控的向量化引擎
        - 无高级功能需求：使用基础向量化引擎

        Args:
            data: 回测数据
            stop_loss_pct: 止损比例
            take_profit_pct: 止盈比例
            max_holding_periods: 最大持有期

        Returns:
            str: "vectorized" 或 "standard"
        """
        # 如果禁用自动选择，使用用户设置
        if not self.auto_select_engine:
            return "vectorized" if (self.use_vectorized_engine and self.vectorized_engine) else "standard"

        # 如果优化引擎不可用或未初始化，使用标准引擎
        if not self.use_vectorized_engine or not self.vectorized_engine:
            self.logger.info("优化引擎不可用，选择标准引擎")
            return "standard"

        # 始终使用向量化引擎（JIT极速）
        # 新增带风控的向量化引擎支持止损/止盈/持有期
        self.logger.info("选择向量化引擎（JIT极速，支持风控）")
        return "vectorized"

    def _run_vectorized_backtest(self, data: pd.DataFrame, signal_col: str, price_col: str,
                                 initial_capital: float, position_size: float,
                                 commission_pct: float = None, slippage_pct: float = None,
                                 min_commission: float = None,
                                 stop_loss_pct: Optional[float] = None,
                                 take_profit_pct: Optional[float] = None,
                                 max_holding_periods: Optional[int] = None,
                                 stamp_tax_pct: float = None,
                                 transfer_fee_pct: float = None,
                                 allow_short: bool = None,
                                 enable_compound: bool = True,
                                 cost_model=None) -> pd.DataFrame:
        """
        使用向量化引擎运行回测

        Args:
            data: 预处理后的数据
            signal_col: 信号列名
            price_col: 价格列名
            initial_capital: 初始资金
            position_size: 仓位大小
            commission_pct: 手续费比例
            slippage_pct: 滑点比例
            min_commission: 最小手续费

        Returns:
            包含回测结果的DataFrame
        """
        cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
            slippage_pct=slippage_pct, min_commission=min_commission,
            stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
            allow_short=allow_short)
        try:
            self.logger.info("使用向量化引擎执行回测")

            # 判断是否需要风控功能
            needs_risk = stop_loss_pct is not None or take_profit_pct is not None or max_holding_periods is not None

            if needs_risk:
                # 使用带风控的向量化引擎
                self.logger.info("启用风控功能（止损/止盈/持有期）")
                vectorized_result = self.vectorized_engine.run_vectorized_backtest_with_risk(
                    data=data,
                    signal_col=signal_col,
                    price_col=price_col,
                    initial_capital=initial_capital,
                    position_size=position_size,
                    cost_model=cm,
                    stop_loss_pct=stop_loss_pct,
                    take_profit_pct=take_profit_pct,
                    max_holding_periods=max_holding_periods
                )
            else:
                # 使用基础向量化引擎
                vectorized_result = self.vectorized_engine.run_vectorized_backtest(
                    data=data,
                    signal_col=signal_col,
                    price_col=price_col,
                    initial_capital=initial_capital,
                    position_size=position_size,
                    cost_model=cm
                )

            # 转换结果格式以兼容统一回测引擎的期望格式
            results = vectorized_result.copy()

            # 确保包含必要的列
            if 'equity' not in results.columns and 'capital' in results.columns:
                results['equity'] = results['capital']

            # Trade reconstruction with the same CostModel (sell-side changes
            # pay stamp tax; buy-side changes do not; min commission applies).
            # Engines are all-in/all-out, so pairing is FIFO whole-position.
            self.trades = []
            if 'position' in results.columns:
                position_changes = results['position'].diff()
                if len(position_changes):
                    position_changes.iloc[0] = results['position'].iloc[0]
                trade_mask = position_changes.abs() > 1e-9  # 碎股/加密小额变化不得被0.001股阈值吞掉
                if trade_mask.any():
                    trade_indices = np.where(trade_mask)[0]
                    open_trades = []
                    _next_trade_id = 0
                    for i in trade_indices:
                        change = position_changes.iloc[i]
                        raw_price = results.iloc[i][price_col] if price_col in results.columns else 0
                        price = cm.execution_price(float(raw_price), is_buy=change > 0) if raw_price else 0
                        current_date = results.index[i] if hasattr(results.index, '__getitem__') else i
                        is_sell_txn = change < 0
                        fees = cm.fees(abs(change) * price, is_sell=is_sell_txn,
                                       trade_date=self._bar_date(results, i))
                        closing = open_trades and (
                            (open_trades[0]['direction'] > 0 and is_sell_txn) or
                            (open_trades[0]['direction'] < 0 and not is_sell_txn))
                        if closing:
                            # 部分平仓/反手:按min配对,剩余仓位保留,超额新开
                            _remaining_change = abs(change)
                            while _remaining_change > 1e-9 and open_trades and (
                                    (open_trades[0]['direction'] > 0 and is_sell_txn) or
                                    (open_trades[0]['direction'] < 0 and not is_sell_txn)):
                                entry = open_trades[0]
                                shares = min(entry['shares'], _remaining_change)
                                _frac = shares / entry['shares'] if entry['shares'] else 0
                                _exit_frac = shares / abs(change) if change else 0
                                direction = entry['direction']
                                gross = (price - entry['entry_price']) * shares * direction
                                total_fees = (entry['fees_total'] * _frac
                                              + fees.total * _exit_frac)
                                self.trades.append({
                                    'trade_id': entry.get('trade_id'),
                                    'partial_close': shares < entry['shares'] * (1 - 1e-9),
                                    'entry_date': entry['entry_date'],
                                    'entry_price': entry['entry_price'],
                                    'exit_date': current_date,
                                    'exit_price': price,
                                    'shares': shares,
                                    'direction': direction,
                                    'commission': (entry['commission'] * _frac
                                                   + fees.commission * _exit_frac),
                                    'stamp_tax': (entry['stamp_tax'] * _frac
                                                  + fees.stamp_tax * _exit_frac),
                                    'transfer_fee': (entry['transfer_fee'] * _frac
                                                     + fees.transfer_fee * _exit_frac),
                                    'trade_profit': gross - total_fees,
                                })
                                _remaining_change -= shares
                                if shares >= entry['shares'] * (1 - 1e-9):  # 残仓不得整笔消失
                                    open_trades.pop(0)
                                else:
                                    entry['shares'] -= shares
                                    entry['fees_total'] *= (1 - _frac)
                                    entry['commission'] *= (1 - _frac)
                                    entry['stamp_tax'] *= (1 - _frac)
                                    entry['transfer_fee'] *= (1 - _frac)
                            if _remaining_change > 1e-9:
                                _next_trade_id += 1
                                open_trades.append({
                                    'trade_id': _next_trade_id,
                                    'entry_date': current_date,
                                    'entry_price': price,
                                    'shares': _remaining_change,
                                    'direction': 1 if change > 0 else -1,
                                    'commission': fees.commission * _remaining_change / abs(change),
                                    'stamp_tax': fees.stamp_tax * _remaining_change / abs(change),
                                    'transfer_fee': fees.transfer_fee * _remaining_change / abs(change),
                                    'fees_total': fees.total * _remaining_change / abs(change),
                                })
                        else:
                            _next_trade_id += 1
                            open_trades.append({
                                'trade_id': _next_trade_id,
                                'entry_date': current_date,
                                'entry_price': price,
                                'shares': abs(change),
                                'direction': 1 if change > 0 else -1,
                                'commission': fees.commission,
                                'stamp_tax': fees.stamp_tax,
                                'transfer_fee': fees.transfer_fee,
                                'fees_total': fees.total,
                            })

            # cumulative_pnl 口径:已实现+未实现-费用 = equity-initial。
            # 旧实现无 entry_price 列时拿 close[0] 冒充入场价逐 bar 编造
            # (实测持仓期 +49000 vs 真实权益 -123,平仓后归 0 抹掉已实现)。
            if 'position' in results.columns:
                self.positions = results['position'].values.astype(float)
            if 'equity' in results.columns:
                self.cumulative_pnl = (results['equity'].values.astype(float)
                                        - float(initial_capital))
                results['cumulative_pnl'] = self.cumulative_pnl

            self.logger.info(f"向量化回测完成，交易次数: {len(self.trades)}")
            return results

        except Exception as e:
            self.logger.error(f"向量化回测失败: {e}")
            # 降级到标准引擎
            self._engine_used = 'standard'
            self.logger.info("降级使用标准引擎")
            self.logger.warning("向量化降级标准引擎，保留止损/止盈/持有期参数")
            # 降级须披露且复利口径不静默翻转(直调方 enable_compound=False)
            if not hasattr(self, '_backtest_warnings'):
                self._backtest_warnings = []
            self._backtest_warnings.append(
                f"向量化引擎失败降级标准引擎: {e}")
            return self._run_core_backtest(
                data, signal_col, price_col, initial_capital,
                position_size, cm.commission_pct, cm.slippage_pct,
                cm.min_commission, stop_loss_pct, take_profit_pct,
                max_holding_periods, enable_compound, cost_model=cm
            )

    def _ensure_datetime_index(self, data: pd.DataFrame):
        """确保数据有正确的日期索引"""
        try:
            if not isinstance(data.index, pd.DatetimeIndex):
                if 'datetime' in data.columns:
                    data['datetime'] = pd.to_datetime(data['datetime'])
                    data.set_index('datetime', inplace=True)
                elif 'date' in data.columns:
                    data['date'] = pd.to_datetime(data['date'])
                    data.set_index('date', inplace=True)
                else:
                    raise ValueError("数据必须有日期索引或datetime/date列,整数索引拒绝伪造1970日期")

            # 检查日期索引是否有序
            if not data.index.is_monotonic_increasing:
                self.logger.warning("日期索引不是单调递增，将进行排序")
                data.sort_index(inplace=True)

        except Exception as e:
            self.logger.error(f"日期索引处理失败: {e}")
            raise

    def _validate_data(self, data: pd.DataFrame, signal_col: str, price_col: str):
        """验证数据完整性"""
        # 检查数据是否为空 - 优雅处理
        if data is None:
            raise ValueError("输入数据为None")
        if data.empty:
            raise ValueError("输入数据为空, 拒绝回测(不返回伪空结果)")

        # 检查必要列
        required_columns = ['open', 'high', 'low', 'close', 'volume']
        missing_columns = [col for col in required_columns if col not in data.columns]

        if missing_columns:
            raise ValueError(f"数据缺少必需列: {missing_columns}")

        # 检查信号和价格列
        if signal_col not in data.columns:
            raise ValueError(f"数据中缺少信号列: {signal_col}")
        if price_col not in data.columns:
            raise ValueError(f"数据中缺少价格列: {price_col}")

        # 检查数据长度 - 优雅处理边界条件
        if len(data) == 0:
            raise ValueError("输入数据为空")
        elif len(data) == 1:
            # 单行数据的特殊处理 - 返回初始资金，不进行交易
            self.logger.warning("单行数据，无法进行交易，返回初始状态")
            return data.copy()  # 返回原数据，后续处理会添加必要的列

        # 检查价格数据合理性和类型
        try:
            # 先清理重复字符串
            data = _clean_repeat_strings_dataframe(data, "backtest_engine")
            
            # 确保价格列是数值类型
            if data[price_col].dtype == 'object':
                self.logger.warning(f"价格列 {price_col} 为对象类型，尝试转换为数值类型")
                data[price_col] = pd.to_numeric(data[price_col], errors='coerce')

            if data[price_col].isna().any() or (data[price_col] <= 0).any():
                raise ValueError(f"价格列 {price_col} 含NaN/非正价格，拒绝回测")
        except Exception as e:
            self.logger.error(f"价格数据类型转换失败: {e}")
            raise ValueError(f"价格数据格式错误: {e}")

        # 检查信号数据合理性和类型
        try:
            # 确保信号列是数值类型
            if data[signal_col].dtype == 'object':
                self.logger.warning(f"信号列 {signal_col} 为对象类型，尝试转换为数值类型")
                data[signal_col] = pd.to_numeric(data[signal_col], errors='coerce')

            unique_signals = data[signal_col].dropna().unique()
            valid_signals = {-1, 0, 1}
            invalid_signals = set(unique_signals) - valid_signals
            if data[signal_col].isna().any() or invalid_signals:
                raise ValueError(f"信号必须为 -1/0/1 且无NaN: {invalid_signals}")
        except Exception as e:
            self.logger.error(f"信号数据类型转换失败: {e}")
            raise ValueError(f"信号数据格式错误: {e}")

        # 必需列缺失值 fail-closed (OHLCV NaN 进引擎会静默扭曲净值)
        _req_null = {c: int(data[c].isnull().sum())
                     for c in required_columns if data[c].isnull().any()}
        if _req_null:
            raise ValueError(f"必需列存在缺失值, 拒绝回测: {_req_null}")
        # 非有限 fail-closed:volume/价格Inf穿透会扭曲净值且删行压缩时间不披露
        import numpy as _np
        _req_inf = {}
        for c in required_columns:
            if pd.api.types.is_numeric_dtype(data[c]):
                _n = int(_np.isinf(data[c].astype(float)).sum())
                if _n:
                    _req_inf[c] = _n
        if _req_inf:
            raise ValueError(f"必需列存在Inf非有限值, 拒绝回测: {_req_inf}")
        null_counts = data.isnull().sum()
        if null_counts.any():
            self.logger.warning(f"数据中存在缺失值: {null_counts[null_counts > 0].to_dict()}")

        # 检查数据类型
        if not pd.api.types.is_numeric_dtype(data[price_col]):
            raise ValueError(f"价格列 {price_col} 必须为数值类型")
        if not pd.api.types.is_numeric_dtype(data[signal_col]):
            raise ValueError(f"信号列 {signal_col} 必须为数值类型")
        return data  # cleaned frame (was discarded by caller)

    def _kdata_preprocess(self, df: pd.DataFrame, context: str = "分析") -> pd.DataFrame:
        """K线数据预处理"""
        try:
            from utils.data_preprocessing import kdata_preprocess
            return kdata_preprocess(df, context)
        except ImportError as e:
            raise ValueError(f"数据预处理模块不可用, 拒绝未清洗回测: {e}") from e
        except Exception as e:
            raise ValueError(f"数据预处理失败, 拒绝回测: {e}") from e

    def _run_core_backtest(self, data: pd.DataFrame, signal_col: str, price_col: str,
                           initial_capital: float, position_size: float,
                           commission_pct: float = None, slippage_pct: float = None,
                           min_commission: float = None,
                           stop_loss_pct: Optional[float] = None,
                           take_profit_pct: Optional[float] = None,
                           max_holding_periods: Optional[int] = None,
                           enable_compound: bool = True,
                           stamp_tax_pct: float = None,
                           transfer_fee_pct: float = None,
                           allow_short: bool = None,
                           cost_model=None) -> pd.DataFrame:
        """运行核心回测逻辑（基于修复版引擎）"""

        # 复制数据用于回测
        results = data.copy()

        self.trades = []  # 复用引擎不得串上一轮交易(含单行分支)
        # 特殊处理：单行数据
        if len(results) == 1:
            self._initialize_result_columns(results, initial_capital)
            # 单行数据不进行交易，保持初始状态
            results.iloc[0, results.columns.get_loc('capital')] = initial_capital
            results.iloc[0, results.columns.get_loc('position')] = 0
            results.iloc[0, results.columns.get_loc('returns')] = 0.0
            self.logger.info("单行数据处理完成，保持初始状态")
            return results

        # 初始化结果列
        self._initialize_result_columns(results, initial_capital)

        # 初始化交易状态
        trade_state = self._initialize_trade_state(initial_capital)
        # Q32: risk state (peak equity / positions) must not leak
        # across backtest runs on a reused engine instance.
        if getattr(self, 'risk_manager', None) is not None and \
                hasattr(self.risk_manager, 'reset'):
            self.risk_manager.reset()

        # 清空交易记录
        self.trades = []

        # 预提取numpy数组，避免循环内pandas .iloc开销（性能提升约40-60%）
        # 预提取numpy数组和不变常量，避免循环内重复计算
        cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
            slippage_pct=slippage_pct, min_commission=min_commission,
            stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
            allow_short=allow_short)
        # Q2: an all-NaN volume column means volume was never supplied
        # (unknown), not that every bar was suspended.
        self._volume_unknown = ('volume' in results.columns
                                and not results['volume'].notna().any())
        price_array = results[price_col].astype(float).values
        signal_array = results[signal_col].astype(float).values
        date_index = results.index
        n_rows = len(results)
        has_risk_manager = self.risk_manager is not None

        capital_col_idx = results.columns.get_loc('capital')
        equity_col_idx = results.columns.get_loc('equity')
        capital_col = results.columns[capital_col_idx]
        equity_col = results.columns[equity_col_idx]
        capital_array = results[capital_col].values.astype(float)
        equity_array = results[equity_col].values.astype(float)
        position_array = results['position'].values.astype(float)

        t_loop_start = time.perf_counter()
        t_last_log = t_loop_start
        risk_check_count = 0
        risk_block_count = 0
        t_risk_total = 0.0

        # 遍历数据进行回测
        for i in range(n_rows):
            current_price = price_array[i]
            # Causal execution: signal formed on bar i-1 close trades on
            # bar i; using signal_array[i] at price_array[i] is same-bar
            # lookahead (other engines already shift).
            current_signal = signal_array[i-1] if i > 0 else 0.0
            current_date = date_index[i]

            # 风控检查在 _process_trading_signals 内开仓点执行:
            # 那里才知道 pending 顺延后的真实信号与实际开仓金额
            # (旧实现在此送检 min(position_size,cap) 的假金额, 实际
            # 开仓却按 position_size 全额, 且 pending 日不复检)。

            # 更新持有期（交易日）
            if trade_state['position'] != 0:
                trade_state['holding_periods'] += 1

            # 检查止损止盈和最大持有期 (台账 B7: 止损/止盈收盘触发
            # 次 bar 成交, 与向量引擎同语义; 持有期已知同 bar)
            _pending_exit = trade_state.get('pending_exit_reason')
            if _pending_exit and trade_state['position'] == 0:
                # 已平仓的旧止损意图不得复活误杀新仓位
                trade_state['pending_exit_reason'] = None
                _pending_exit = None
            if _pending_exit and trade_state['position'] != 0:
                exit_triggered, exit_reason = True, _pending_exit
                trade_state['pending_exit_reason'] = None
            else:
                exit_triggered, exit_reason = self._check_exit_conditions(
                    trade_state, current_price, stop_loss_pct, take_profit_pct, max_holding_periods
                )
                if exit_triggered and exit_reason.startswith(('Stop Loss', 'Take Profit')):
                    trade_state['pending_exit_reason'] = exit_reason
                    exit_triggered, exit_reason = False, ''

            # 处理交易信号
            self._process_trading_signals(
                results, i, trade_state, current_signal, current_price,
                exit_triggered, exit_reason, enable_compound, cm.commission_pct,
                cm.slippage_pct, cm.min_commission, position_size,
                cm.stamp_tax_pct, cost_model=cm
            )

            # 更新账户状态
            trade_state['_equity'] = trade_state['current_equity']
            trade_state['_capital'] = trade_state['current_capital']
            self._update_account_status_numpy(capital_array, equity_array, i, trade_state, current_price)
            position_array[i] = trade_state['position']
            trade_state['peak_equity'] = max(
                trade_state.get('peak_equity', 0.0),
                trade_state['current_equity'])
            if has_risk_manager:
                # sync real holdings/peak so risk checks are not self-certifying
                self.risk_manager.current_equity = trade_state['current_equity']
                self.risk_manager.peak_equity = trade_state['peak_equity']
                if trade_state['position'] != 0:
                    self.risk_manager.current_positions['backtest'] = {
                        'amount': abs(trade_state['shares'] * current_price)}
                else:
                    self.risk_manager.current_positions.pop('backtest', None)

        # 将结果写回DataFrame（向量化批量赋值）
        results.iloc[:, capital_col_idx] = capital_array
        results.iloc[:, equity_col_idx] = equity_array
        results['position'] = position_array

        t_loop = time.perf_counter() - t_loop_start
        self.logger.info(f"[回测循环] 完成 | 总耗时={t_loop:.4f}s | 步数={n_rows} | 平均每步={t_loop/n_rows*1000:.3f}ms")
        _rs = getattr(self, '_risk_stats', {})
        if _rs.get('risk_checks'):
            self.logger.info(
                f"[风险管理] 检查次数={_rs['risk_checks']} | "
                f"阻止开仓={_rs.get('risk_blocked_opens', 0)} | "
                f"缩仓开仓={_rs.get('risk_capped_opens', 0)}")

        # 向量化计算收益率（替换循环内逐笔计算，性能提升约15-25%）
        results['returns'] = results['equity'].pct_change().fillna(0.0)
        # 与向量化路同口径:已实现+未实现-费用 = equity-initial
        results['cumulative_pnl'] = (results['equity'].values.astype(float)
                                      - float(initial_capital))

        return results

    def _initialize_result_columns(self, results: pd.DataFrame, initial_capital: float = 100000):
        """初始化结果列"""
        columns_to_add = [
            'position', 'entry_price', 'entry_date', 'exit_price', 'exit_date',
            'holding_periods', 'exit_reason', 'capital', 'equity', 'returns',
            'trade_profit', 'commission', 'stamp_tax', 'transfer_fee',
            'shares', 'trade_value'
        ]

        for col in columns_to_add:
            if col in ['entry_price', 'exit_price', 'trade_profit', 'commission', 'stamp_tax', 'transfer_fee', 'returns', 'trade_value']:
                results[col] = 0.0
            elif col in ['entry_date', 'exit_date', 'exit_reason']:
                results[col] = None
            elif col in ['position', 'holding_periods', 'shares']:
                results[col] = 0
            elif col in ['capital', 'equity']:
                results[col] = float(initial_capital)

    def _initialize_trade_state(self, initial_capital: float) -> Dict[str, Any]:
        """初始化交易状态"""
        return {
            'position': 0,
            'entry_price': 0.0,
            'entry_date': None,
            'holding_periods': 0,
            'initial_capital': initial_capital,
            'current_capital': initial_capital,
            'current_equity': initial_capital,
            'peak_equity': float(initial_capital),
            'shares': 0,
            'shares_opened': 0,
            'entry_value': 0.0,
            'entry_fees_total': 0.0,
            'open_trade_idx': None,
            'pending_signal': 0.0,
            'pending_expires_bar': None,
            'pending_reason': None,
            'pending_exit_reason': None,
        }

    def _check_exit_conditions(self, trade_state: Dict[str, Any], current_price: float,
                               stop_loss_pct: Optional[float], take_profit_pct: Optional[float],
                               max_holding_periods: Optional[int]) -> Tuple[bool, str]:
        """检查退出条件. Stop/take semantics (台账 B7): triggered on
        this bar's price_col (close), filled NEXT bar (pending_exit_reason
        carried by caller). Intraday gap-through-stop not modelled."""
        if trade_state['position'] == 0:
            return False, ''

        # 止损检查
        if stop_loss_pct is not None:
            if (trade_state['position'] > 0 and
                    current_price <= trade_state['entry_price'] * (1 - stop_loss_pct)):
                return True, 'Stop Loss (next-bar)'
            elif (trade_state['position'] < 0 and
                  current_price >= trade_state['entry_price'] * (1 + stop_loss_pct)):
                return True, 'Stop Loss (next-bar)'

        # 止盈检查
        if take_profit_pct is not None:
            if (trade_state['position'] > 0 and
                    current_price >= trade_state['entry_price'] * (1 + take_profit_pct)):
                return True, 'Take Profit (next-bar)'
            elif (trade_state['position'] < 0 and
                  current_price <= trade_state['entry_price'] * (1 - take_profit_pct)):
                return True, 'Take Profit (next-bar)'

        # 最大持有期检查
        if max_holding_periods is not None and trade_state['holding_periods'] >= max_holding_periods:
            return True, 'Max Holding Period'

        return False, ''

    def _calculate_execution_price(self, results: pd.DataFrame, i: int, 
                                   base_price: float, is_buy: bool, 
                                   slippage_pct: float = None) -> float:
        """
        计算实际成交价格（P0-3修复：支持多种成交模型）
        
        Args:
            results: 回测结果DataFrame
            i: 当前索引
            base_price: 基准价格
            is_buy: 是否买入
            slippage_pct: 滑点比例
            
        Returns:
            float: 实际成交价格
        """
        if slippage_pct is None:
            slippage_pct = DEFAULT_COST_MODEL.slippage_pct
        execution_model = self._execution_model_cached

        if execution_model in ('vwap', 'typical_price'):
            px = self._calculate_typical_price(
                results, i, base_price, is_buy, slippage_pct)
        elif execution_model == 'random':
            px = self._calculate_random_price(results, i, base_price, is_buy, slippage_pct)
        elif is_buy:
            px = base_price * (1 + slippage_pct)
        else:
            px = base_price * (1 - slippage_pct)
        # Q10: a fill cannot print outside TODAY's traded range. The
        # vwap/random models are seeded from yesterday's high/low and
        # could fill above today's high / below today's low.
        # B7: fixed-slippage model must NOT be clamped -- clamping to
        # [low,high] silently erases slippage exactly when close==high
        # (buy) / close==low (sell), systematically optimistic.
        if execution_model not in ('vwap', 'typical_price', 'random'):
            return float(px)
        try:
            row = results.iloc[i]
            lo, hi = row.get('low'), row.get('high')
            if lo is not None and hi is not None and \
                    pd.notna(lo) and pd.notna(hi) and 0 < float(lo) <= float(hi):
                px = min(max(float(px), float(lo)), float(hi))
        except Exception:
            pass
        return float(px)
    
    @staticmethod
    def _deterministic_seed(*args) -> int:
        combined = '|'.join(str(a) for a in args)
        return int(hashlib.sha256(combined.encode()).hexdigest()[:16], 16)

    def _calculate_typical_price(self, results: pd.DataFrame, i: int,
                                 base_price: float, is_buy: bool,
                                 slippage_pct: float = None) -> float:
        """典型价成交模型 (旧名 'vwap', 并非真 VWAP)。

        无日内量价数据时用前一日高/低与基准价的典型价近似。旧实现
        双向折价 typical*(1-0.001*量因子) + 随机 +-0.2% + 滑点减半,
        买入系统性便宜、期望成交价优于基准, 是乐观偏差。现改为:
        冲击折价只取不利侧(买加价/卖减价)、滑点全额、去掉随机项,
        且成交价不优于 fixed 模型(买 >= base*(1+slip),
        卖 <= base*(1-slip))。量参与率上限在开/平仓计划中执行。
        """
        if slippage_pct is None:
            slippage_pct = DEFAULT_COST_MODEL.slippage_pct
        try:
            if i > 0:
                prev_row = results.iloc[i - 1]
                high = prev_row.get('high', base_price * 1.02)
                low = prev_row.get('low', base_price * 0.98)
                volume = prev_row.get('volume', 1000000)
            else:
                high = base_price * 1.02
                low = base_price * 0.98
                volume = 1000000
            if pd.isna(high) or high <= 0:
                high = base_price * 1.02
            if pd.isna(low) or low <= 0:
                low = base_price * 0.98
            if pd.isna(volume) or volume <= 0:
                volume = 1000000
            typical_price = (float(high) + float(low) + base_price) / 3.0
            volume_factor = min(float(volume) / 10000000.0, 1.0)
            impact = 0.001 * volume_factor  # 不利侧冲击, 不再双向折价
            if is_buy:
                px = typical_price * (1 + impact + slippage_pct)
                px = max(px, base_price * (1 + slippage_pct))
            else:
                px = typical_price * (1 - impact - slippage_pct)
                px = min(px, base_price * (1 - slippage_pct))
            self.logger.debug(
                f"典型价成交: 基准={base_price:.2f}, 成交={px:.2f}, "
                f"典型价={typical_price:.2f}")
            return float(px)
        except Exception as e:
            self.logger.warning(f"典型价计算失败, 使用固定价格: {e}")
            return base_price * (1 + slippage_pct) if is_buy \
                else base_price * (1 - slippage_pct)

    # 兼容旧调用名: 语义已改为典型价模型, 不是真 VWAP。
    _calculate_vwap_price = _calculate_typical_price

    def _calculate_random_price(self, results: pd.DataFrame, i: int,
                                base_price: float, is_buy: bool,
                                slippage_pct: float = None) -> float:
        """
        计算随机成交价格（模拟日内波动成交，使用前一日高低价避免look-ahead bias）
        
        Args:
            results: 回测结果DataFrame
            i: 当前索引
            base_price: 基准价格
            is_buy: 是否买入
            slippage_pct: 滑点比例
            
        Returns:
            float: 随机成交价格
        """
        if slippage_pct is None:
            slippage_pct = DEFAULT_COST_MODEL.slippage_pct
        try:
            if i > 0:
                prev_row = results.iloc[i - 1]
                high = prev_row.get('high', base_price * 1.02)
                low = prev_row.get('low', base_price * 0.98)
            else:
                high = base_price * 1.02
                low = base_price * 0.98
            
            if pd.isna(high) or high <= 0:
                high = base_price * 1.02
            if pd.isna(low) or low <= 0:
                low = base_price * 0.98
            
            seed = self._deterministic_seed(i, results.index[i])
            random_price = random.Random(seed).uniform(low, high)
            
            if is_buy:
                random_price = max(random_price, base_price * (1 + slippage_pct))
            else:
                random_price = min(random_price, base_price * (1 - slippage_pct))
            
            self.logger.debug(f"随机成交价: 基准价={base_price:.2f}, 随机价={random_price:.2f}")
            
            return random_price
            
        except Exception as e:
            self.logger.warning(f"随机价格计算失败，使用固定价格: {e}")
            if is_buy:
                return base_price * (1 + slippage_pct)
            else:
                return base_price * (1 - slippage_pct)

    def _bar_date(self, results: pd.DataFrame, i: int):
        for _c in ('date', 'trade_date', 'datetime'):
            if _c in results.columns:
                return results[_c].iloc[i]
        return results.index[i]

    def _limit_prices_at(self, results: pd.DataFrame, i: int):
        """(limit_up, limit_down) for bar i or (None, None)."""
        from core.quant_rules import limit_prices, parse_is_st
        row = results.iloc[i]
        prev_close = None
        _has_prev_col = any(_c in results.columns
                            for _c in ('prev_close', 'pre_close'))
        for _c in ('prev_close', 'pre_close'):
            if _c in results.columns and pd.notna(row.get(_c)):
                prev_close = float(row[_c]); break
        if prev_close is None and not _has_prev_col and i > 0 \
                and 'close' in results.columns:
            _pc = results['close'].iloc[i - 1]
            prev_close = float(_pc) if pd.notna(_pc) else None
        code = None
        for _c in ('symbol', 'code', 'stock_code', 'ts_code'):
            if _c in results.columns and pd.notna(row.get(_c)) \
                    and str(row[_c]).strip():
                code = str(row[_c]); break
        if prev_close is None or prev_close <= 0:
            return None, None
        try:
            return limit_prices(prev_close, code or '600000',
                                parse_is_st(row.get('is_st', False)))
        except ValueError:
            return None, None

    def _exec_crosses_limit(self, results, i, exec_price, is_buy) -> bool:
        """Slippage-adjusted exec price beyond the daily limit cannot
        fill (queue at limit). Clamping to the limit price would
        erase slippage and fabricate a limit-price fill; filling
        beyond it is impossible. Caller blocks + pendings instead."""
        up, down = self._limit_prices_at(results, i)
        if is_buy:
            return up is not None and exec_price > up + 1e-9
        return down is not None and exec_price < down - 1e-9

    def _tradeability_at(self, results: pd.DataFrame, i: int,
                           price: float):
        """core.quant_rules.tradeability for bar i (Q9).

        prev_close from an explicit prev_close/pre_close column when
        present, else yesterday's close. Volume only gates when the
        column exists (missing volume = unknown, Q2, not suspension);
        a present NaN/0 volume is a no-trade bar. Code defaults to a
        main-board code only when the frame carries none -- same
        convention as the vectorized core."""
        from core.quant_rules import parse_is_st, tradeability
        row = results.iloc[i]
        prev_close = None
        _has_prev_col = any(_c in results.columns for _c in ('prev_close', 'pre_close'))
        for _c in ('prev_close', 'pre_close'):
            if _c in results.columns and pd.notna(row.get(_c)):
                prev_close = float(row[_c]); break
        # R3: column present but missing that bar -> no fallback (ex-div).
        if prev_close is None and not _has_prev_col and i > 0 and 'close' in results.columns:
            _pc = results['close'].iloc[i - 1]
            prev_close = float(_pc) if pd.notna(_pc) else None
        code = None
        for _c in ('symbol', 'code', 'stock_code', 'ts_code'):
            if _c in results.columns and pd.notna(row.get(_c)) \
                    and str(row[_c]).strip():
                code = str(row[_c]); break
        if 'volume' not in results.columns or \
                getattr(self, '_volume_unknown', False):
            volume = None
        elif pd.notna(row.get('volume')):
            volume = float(row['volume'])
        else:
            volume = float('nan')  # present column, missing print
        is_st = parse_is_st(row.get('is_st', False))
        # R6: absent/empty code = labelled main-board assumption (see
        # result warnings), consistent with vector core; a present but
        # unknown code still fail-closes inside tradeability.
        return tradeability(code or '600000', float(price), prev_close,
                            volume, row.get('tradestatus'), is_st)

    # ---- pending / risk helpers -------------------------------------
    def _set_pending(self, trade_state, signal, i, reason,
                     expire=True):
        """顺延意图。event 型带过期(pending_expiry_bars 个执行 bar
        内重试); state 型保持旧的无过期携带(兼容)。止损等退出意图
        expire=False: 条件每 bar 重触发, 不应过期消失。"""
        trade_state['pending_signal'] = float(signal)
        trade_state['pending_reason'] = reason
        if expire and getattr(self, '_signal_semantics', 'state') == 'event':
            # 保留原始过期点: 重试再被拒不续期, 否则永不过期。
            if not trade_state.get('pending_expires_bar'):
                trade_state['pending_expires_bar'] = (
                    i + int(getattr(self, '_pending_expiry_bars', 5)))
        else:
            trade_state['pending_expires_bar'] = None
        stats = getattr(self, '_risk_stats', None)
        if stats is not None:
            stats['pending_set'] = stats.get('pending_set', 0) + 1

    @staticmethod
    def _clear_pending(trade_state):
        trade_state['pending_signal'] = 0.0
        trade_state['pending_expires_bar'] = None
        trade_state['pending_reason'] = None

    def _participation_cap_shares(self, results, i):
        """量参与率上限股数; 量未知/未设限返回 None(不设限, 结果标注)。"""
        rate = getattr(self, '_max_participation_rate', None)
        if rate is None or 'volume' not in results.columns or \
                getattr(self, '_volume_unknown', False):
            return None
        vol = results['volume'].iloc[i]
        if vol is None or not pd.notna(vol) or float(vol) <= 0:
            return 0
        return int(float(rate) * float(vol))

    def _plan_open_position(self, results, i, trade_state, signal, price,
                            enable_compound, position_size, cm):
        """开仓计划: 实际股数/成交价/金额。风控送检金额与实际开仓
        金额同源于此计划, 不再送检假金额。风控开启时预算先按
        min(最大总仓, 单股上限)*权益缩仓(执行限制而非整单拒绝:
        单股回测 position_size=1 是策略定义, 缩到上限并标注)。"""
        is_buy = signal > 0
        actual_price = self._calculate_execution_price(
            results, i, price, is_buy, cm.slippage_pct)
        equity = float(trade_state['current_capital'])  # flat: equity=cash
        _base = (equity if enable_compound else
                 min(trade_state.get('initial_capital', equity), equity))
        budget = _base * position_size
        risk_capped = False
        if getattr(self, '_enforce_risk_limits', True) and \
                getattr(self, 'risk_manager', None) is not None:
            _lims = [getattr(self.risk_manager, 'max_position_size', 1.0),
                     getattr(self.risk_manager, 'max_single_position', 1.0)]
            if any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(v) or not (0 < v <= 1) for v in _lims):
                budget = 0.0  # NaN限额fail-closed不静默放行
                risk_capped = True
                cap_frac = 0.0
            else:
                cap_frac = min(float(_lims[0]), float(_lims[1]))
            if budget > cap_frac * equity:
                budget = cap_frac * equity
                risk_capped = True
        if actual_price <= 0 or budget <= 0:
            shares = 0
        elif is_buy:
            shares = int(budget / (actual_price * (
                1.0 + cm.commission_pct + cm.transfer_fee_pct)))
            if shares * actual_price * cm.commission_pct < cm.min_commission:
                shares = int((budget - cm.min_commission) / (
                    actual_price * (1.0 + cm.transfer_fee_pct))) \
                    if budget > cm.min_commission else 0
        else:
            shares = int(budget / (actual_price * (
                1.0 + cm.commission_pct + cm.stamp_tax_pct
                + cm.transfer_fee_pct)))
            if shares * actual_price * cm.commission_pct < cm.min_commission:
                shares = int((budget - cm.min_commission) / (
                    actual_price * (1.0 + cm.stamp_tax_pct
                                    + cm.transfer_fee_pct))) \
                    if budget > cm.min_commission else 0
        shares = int(cm.round_down_lot(shares))
        participation_capped = False
        cap_shares = self._participation_cap_shares(results, i)
        if cap_shares is not None and shares > cap_shares:
            shares = int(cm.round_down_lot(cap_shares))
            participation_capped = True
        return {
            'shares': shares, 'actual_price': float(actual_price),
            'amount': shares * float(actual_price), 'budget': budget,
            'equity': equity, 'risk_capped': risk_capped,
            'participation_capped': participation_capped,
        }

    def _risk_gate_open(self, trade_state, signal, price, plan):
        """开仓点风控: 最大总仓/单股(计划已缩仓, 此处按实际金额复核)
        + 最大回撤 + RiskManager.check_trade(送检=实际开仓金额)。
        返回 (ok, reason)。RiskManager 不可用且风控开启 -> fail-closed。"""
        if not getattr(self, '_enforce_risk_limits', True):
            return True, ''
        stats = getattr(self, '_risk_stats', None)
        if stats is not None:
            stats['risk_checks'] = stats.get('risk_checks', 0) + 1
        rm = getattr(self, 'risk_manager', None)
        if rm is None:
            if stats is not None:
                stats['fail_closed_blocks'] = \
                    stats.get('fail_closed_blocks', 0) + 1
                stats['risk_blocked_opens'] = \
                    stats.get('risk_blocked_opens', 0) + 1
            return False, 'risk_manager_unavailable_fail_closed'
        equity = plan['equity']
        amount = plan['amount']
        peak = max(float(trade_state.get('peak_equity', equity) or equity),
                   equity)
        # 同步真实状态, 不让 RiskManager 自证
        rm.current_equity = equity
        rm.peak_equity = peak
        rm.current_positions = {}
        if not hasattr(rm, 'max_drawdown'):
            return False, 'risk_manager_missing_max_drawdown_fail_closed'
        if isinstance(rm.max_drawdown, bool) or not isinstance(rm.max_drawdown, (int, float)) \
                or not math.isfinite(rm.max_drawdown) or not (0 < rm.max_drawdown <= 1):
            return False, 'risk_manager_invalid_max_drawdown_fail_closed'
        max_dd = float(rm.max_drawdown)
        drawdown = (peak - equity) / peak if peak > 0 else 0.0
        if drawdown >= max_dd:
            if stats is not None:
                stats['risk_blocked_opens'] = \
                    stats.get('risk_blocked_opens', 0) + 1
            return False, f'max_drawdown({drawdown:.2%}>={max_dd:.2%})'
        if not (hasattr(rm, 'max_position_size')
                and hasattr(rm, 'max_single_position')):
            return False, 'risk_manager_missing_position_limits_fail_closed'
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
               or not math.isfinite(v) or not (0 < v <= 1)
               for v in (rm.max_position_size, rm.max_single_position)):
            return False, 'risk_manager_invalid_position_limits_fail_closed'
        cap_frac = min(float(rm.max_position_size),
                       float(rm.max_single_position))
        if equity <= 0 or amount > cap_frac * equity * (1 + 1e-9):
            if stats is not None:
                stats['risk_blocked_opens'] = \
                    stats.get('risk_blocked_opens', 0) + 1
            return False, 'position_limit'
        # 送检金额 = 实际开仓金额 (shares*实际成交价)
        if not rm.check_trade(signal, price, equity, amount=amount):
            if stats is not None:
                stats['risk_blocked_opens'] = \
                    stats.get('risk_blocked_opens', 0) + 1
            return False, 'risk_manager_check_trade'
        return True, ''

    def _process_trading_signals(self, results: pd.DataFrame, i: int,
                                 trade_state: Dict[str, Any], signal: float,
                                 price: float, exit_triggered: bool, exit_reason: str,
                                 enable_compound: bool, commission_pct: float = None,
                                 slippage_pct: float = None, min_commission: float = None,
                                 position_size: float = 1.0, stamp_tax_pct: float = None,
                                 transfer_fee_pct: float = None,
                                 allow_short: bool = None, cost_model=None):
        """处理交易信号. Costs from one CostModel; A-share short opening is
        rejected unless allow_short (closing is never risk-gated).

        信号语义: state=持续意图(兼容旧行为, pending 无过期携带);
        event=一次性事件, 被风控/门控/T+1/参与率拒绝进 pending,
        pending_expiry_bars 内每执行 bar 复检风控+门控, 过期作废,
        新非零信号覆盖 pending。"""
        cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
            slippage_pct=slippage_pct, min_commission=min_commission,
            stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
            allow_short=allow_short)
        _pending = trade_state.get('pending_signal', 0.0) or 0.0
        _expires = trade_state.get('pending_expires_bar')
        if _pending != 0 and _expires is not None and i > _expires:
            self._clear_pending(trade_state)
            _pending = 0.0
            stats = getattr(self, '_risk_stats', None)
            if stats is not None:
                stats['pending_expired'] = \
                    stats.get('pending_expired', 0) + 1
            self.logger.debug(f"pending 事件过期作废: bar={i}")
        _pos = trade_state.get('position', 0)
        _exit_pending = (_pending != 0 and _pos != 0 and _pending == -_pos)
        if signal == 0 and _pending != 0 and not exit_triggered:
            signal = _pending
        elif signal != 0 and _exit_pending and signal == _pos and not exit_triggered:
            # 同向新信号不得静默丢弃部分平仓/风控退出残仓意图:
            # 退出 pending 优先,本 bar 继续平残仓
            signal = _pending
        elif signal != 0:
            # fresh nonzero signal supersedes blocked pending intent
            self._clear_pending(trade_state)
        _tb = self._tradeability_at(results, i, price)
        exited_this_bar = False
        _entry = trade_state.get('entry_date')
        _same_day = (_entry is not None and
                     str(_entry)[:10] == str(results.index[i])[:10])
        _can_close = (_tb.can_sell if trade_state['position'] > 0
                      else _tb.can_buy)
        if (trade_state['position'] != 0 and not _same_day and
                (signal == -trade_state['position'] or exit_triggered)):
            if _can_close:
                _closed = self._execute_close_position(
                    results, i, trade_state, price, exit_reason or 'Signal',
                    cost_model=cm)
                if _closed is True:
                    exited_this_bar = True
                    self._clear_pending(trade_state)
                elif _closed == 'partial':
                    # 参与率上限部分平仓: 剩余仓位顺延下一 bar 继续平
                    self._set_pending(
                        trade_state, -trade_state['position'], i,
                        'participation_partial_close',
                        expire=False)  # 已部分成交的退出残仓不过期搁浅
                else:
                    self._set_pending(
                        trade_state, -trade_state['position'], i,
                        'participation_cap_close',
                        expire=not exit_triggered)
            else:
                self._set_pending(
                    trade_state, -trade_state['position'], i,
                    f'market_gate:{_tb.reason}', expire=not exit_triggered)
                self.logger.debug(
                    f"平仓被市场规则顺延({_tb.reason}): bar={i}")
        _can_open = _tb.can_buy if signal > 0 else _tb.can_sell
        if (not exited_this_bar and trade_state['position'] == 0
                and signal != 0 and cm.can_open(signal, 0)):
            if not _can_open:
                self._set_pending(trade_state, signal, i,
                                  f'market_gate:{_tb.reason}')
            elif self._exec_crosses_limit(
                    results, i,
                    self._calculate_execution_price(
                        results, i, price, signal > 0, cm.slippage_pct),
                    signal > 0):
                self._set_pending(trade_state, signal, i,
                                  'limit_price_slippage_cross')
            else:
                plan = self._plan_open_position(
                    results, i, trade_state, signal, price,
                    enable_compound, position_size, cm)
                if plan['shares'] <= 0:
                    # 预算/整手/参与率不足: event 顺延重试(量/价变化
                    # 后可能可开), state 携带同旧 pending 行为
                    self._set_pending(
                        trade_state, signal, i,
                        'participation_cap' if plan['participation_capped']
                        else 'insufficient_budget_or_lot')
                else:
                    # pending 执行日同样复检风控(不只首日)
                    risk_ok, risk_reason = self._risk_gate_open(
                        trade_state, signal, price, plan)
                    if not risk_ok:
                        self._set_pending(trade_state, signal, i,
                                          f'risk:{risk_reason}')
                        self.logger.debug(
                            f"开仓被风控拒绝({risk_reason}): bar={i}")
                    else:
                        self._execute_open_position(
                            results, i, trade_state, signal, price,
                            enable_compound, position_size=position_size,
                            cost_model=cm, plan=plan)
                        if trade_state['position'] != 0:
                            self._clear_pending(trade_state)
                            stats = getattr(self, '_risk_stats', None)
                            if stats is not None:
                                if plan['risk_capped']:
                                    stats['risk_capped_opens'] = stats.get(
                                        'risk_capped_opens', 0) + 1
                                if plan['participation_capped']:
                                    stats['participation_capped_fills'] = \
                                        stats.get(
                                            'participation_capped_fills',
                                            0) + 1
        # T+1: 当日买入当日卖出信号顺延到下一交易日
        if (trade_state['position'] != 0 and _same_day
                and signal == -trade_state['position']):
            self._set_pending(trade_state, signal, i, 't_plus_1')
        # T+1挡住的止损/止盈/持有期退出意图保留pending至下一交易日:
        # 此前pending_exit_reason在尝试bar被消费清掉、同日挡住后
        # 意图消失,价格次日恢复便永不退出。逐bar同日重挂,下一
        # 交易日由主循环消费执行(理由保留);已平仓时主循环会清掉
        # 旧意图不误杀新仓。
        if trade_state['position'] != 0 and _same_day and exit_triggered:
            trade_state['pending_exit_reason'] = (
                exit_reason or 'Risk Exit (t_plus_1_pending)')

    def _execute_open_position(self, results: pd.DataFrame, i: int,
                               trade_state: Dict[str, Any], signal: float,
                               price: float, enable_compound: bool,
                               commission_pct: float = None, slippage_pct: float = None,
                               min_commission: float = None, position_size: float = 0.9,
                               stamp_tax_pct: float = None,
                               transfer_fee_pct: float = None,
                               allow_short: bool = None, cost_model=None,
                               plan: Dict[str, Any] = None):
        """执行开仓 (long by default; short only if CostModel.allow_short).
        plan 为风控已送检的开仓计划; 无 plan 时按同一计划函数计算。"""
        cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
            slippage_pct=slippage_pct, min_commission=min_commission,
            stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
            allow_short=allow_short)
        if not cm.can_open(signal, trade_state['position']):
            return  # A-share: short opening rejected, stay flat
        current_date = results.index[i]
        is_buy = signal > 0
        direction = "LONG" if is_buy else "SHORT"
        if plan is None:
            plan = self._plan_open_position(
                results, i, trade_state, signal, price, enable_compound,
                position_size, cm)
        shares = int(plan['shares'])
        actual_price = float(plan['actual_price'])
        if shares > 0:
            trade_value = shares * actual_price
            fees = cm.fees(trade_value, is_sell=not is_buy,
                           trade_date=self._bar_date(results, i))
            trade_state['position'] = 1 if is_buy else -1
            trade_state['entry_price'] = actual_price
            trade_state['entry_date'] = current_date
            trade_state['shares'] = shares
            trade_state['shares_opened'] = shares
            trade_state['entry_value'] = trade_value
            trade_state['entry_fees_total'] = fees.total
            trade_state['holding_periods'] = 0
            if is_buy:
                trade_state['current_capital'] -= trade_value + fees.total
            else:
                trade_state['current_capital'] += trade_value - fees.total
            results.loc[results.index[i], 'position'] = int(trade_state['position'])
            results.loc[results.index[i], 'entry_price'] = float(actual_price)
            results.loc[results.index[i], 'entry_date'] = current_date
            results.loc[results.index[i], 'shares'] = int(shares)
            results.loc[results.index[i], 'commission'] = float(fees.commission)
            if 'stamp_tax' in results.columns:
                results.loc[results.index[i], 'stamp_tax'] = float(fees.stamp_tax)
            if 'transfer_fee' in results.columns:
                results.loc[results.index[i], 'transfer_fee'] = float(fees.transfer_fee)
            _tid = getattr(self, '_next_trade_id', 0) + 1
            self._next_trade_id = _tid
            trade_state['trade_id'] = _tid
            self.trades.append({
                'trade_id': _tid,
                'entry_date': current_date,
                'entry_price': actual_price,
                'position': trade_state['position'],
                'shares': shares,
                'commission': fees.commission,
                'stamp_tax': fees.stamp_tax,
                'transfer_fee': fees.transfer_fee,
                'entry_value': trade_value,
                'risk_capped': bool(plan.get('risk_capped')),
                'participation_capped': bool(
                    plan.get('participation_capped')),
            })
            trade_state['open_trade_idx'] = len(self.trades) - 1
            self.logger.debug(
                f"[交易执行] OPEN {direction} | price={actual_price:.4f} "
                f"| shares={shares} | commission={fees.commission:.2f}")

    def _execute_close_position(self, results: pd.DataFrame, i: int,
                                trade_state: Dict[str, Any], price: float, exit_reason: str,
                                commission_pct: float = None, slippage_pct: float = None,
                                min_commission: float = None, stamp_tax_pct: float = None,
                                transfer_fee_pct: float = None,
                                allow_short: bool = None, cost_model=None):
        """执行平仓. Sell-close pays stamp tax; cover (buy) does not.
        参与率上限时部分平仓并保留剩余仓位。返回 True=全平,
        'partial'=部分平, False=参与率挡住未平。"""
        if trade_state['position'] == 0:
            return False
        cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
            slippage_pct=slippage_pct, min_commission=min_commission,
            stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
            allow_short=allow_short)
        current_date = results.index[i]
        is_sell = trade_state['position'] > 0
        held = int(trade_state['shares'])
        close_shares = held
        cap_shares = self._participation_cap_shares(results, i)
        if cap_shares is not None and close_shares > cap_shares:
            close_shares = int(cm.round_down_lot(int(cap_shares)))  # 部分平仓整手,碎股清仓才非整手
            stats = getattr(self, '_risk_stats', None)
            if stats is not None:
                stats['participation_capped_fills'] = stats.get(
                    'participation_capped_fills', 0) + 1
        if close_shares <= 0:
            return False
        partial = close_shares < held
        actual_price = self._calculate_execution_price(
            results, i, price, not is_sell, cm.slippage_pct)
        if self._exec_crosses_limit(results, i, actual_price,
                                    is_buy=not is_sell):
            return False  # limit-blocked; caller pendings the exit
        trade_value = close_shares * actual_price
        fees = cm.fees(trade_value, is_sell=is_sell,
                       trade_date=self._bar_date(results, i))
        if trade_state['position'] > 0:
            gross = close_shares * (actual_price - trade_state['entry_price'])
        else:
            gross = close_shares * (trade_state['entry_price'] - actual_price)
        opened = int(trade_state.get('shares_opened') or held)
        _entry_fees = float(trade_state.get('entry_fees_total', 0.0)) * \
            (close_shares / opened if opened else 1.0)
        net_profit = gross - fees.total - _entry_fees
        if is_sell:
            trade_state['current_capital'] += trade_value - fees.total
        else:
            trade_state['current_capital'] -= trade_value + fees.total
        results.loc[results.index[i], 'exit_price'] = float(actual_price)
        results.loc[results.index[i], 'exit_date'] = current_date
        results.loc[results.index[i], 'exit_reason'] = exit_reason
        results.loc[results.index[i], 'trade_profit'] = \
            float(results.loc[results.index[i], 'trade_profit']) + net_profit
        results.loc[results.index[i], 'commission'] += float(fees.commission)
        if 'stamp_tax' in results.columns:
            results.loc[results.index[i], 'stamp_tax'] += float(fees.stamp_tax)
        if 'transfer_fee' in results.columns:
            results.loc[results.index[i], 'transfer_fee'] += float(fees.transfer_fee)
        results.loc[results.index[i], 'holding_periods'] = int(trade_state['holding_periods'])
        _idx = trade_state.get('open_trade_idx')
        if partial:
            stats = getattr(self, '_risk_stats', None)
            if stats is not None:
                stats['partial_closes'] = stats.get('partial_closes', 0) + 1
            self.trades.append({
                'trade_id': trade_state.get('trade_id'),
                'entry_date': trade_state['entry_date'],
                'entry_price': trade_state['entry_price'],
                'position': trade_state['position'],
                'shares': close_shares,
                'exit_date': current_date,
                'exit_price': actual_price,
                'exit_reason': exit_reason + ' (partial, participation cap)',
                'holding_periods': trade_state['holding_periods'],
                'trade_profit': net_profit,
                'exit_commission': fees.commission,
                'exit_stamp_tax': fees.stamp_tax,
                'exit_transfer_fee': fees.transfer_fee,
                'partial_close': True,
            })
            trade_state['shares'] = held - close_shares
            trade_state['entry_value'] = \
                trade_state['shares'] * trade_state['entry_price']
            return 'partial'
        if _idx is not None and 0 <= _idx < len(self.trades):
            self.trades[_idx].update({
                'shares': close_shares,  # 末笔切片量,防与partial重复计数
                'exit_date': current_date,
                'exit_price': actual_price,
                'exit_reason': exit_reason,
                'holding_periods': trade_state['holding_periods'],
                'trade_profit': net_profit,
                'exit_commission': fees.commission,
                'exit_stamp_tax': fees.stamp_tax,
                'exit_transfer_fee': fees.transfer_fee,
            })
        trade_state['position'] = 0
        trade_state['entry_price'] = 0.0
        trade_state['entry_date'] = None
        trade_state['shares'] = 0
        trade_state['shares_opened'] = 0
        trade_state['entry_value'] = 0.0
        trade_state['entry_fees_total'] = 0.0
        trade_state['open_trade_idx'] = None
        trade_state['holding_periods'] = 0
        return True

    def _update_account_status_numpy(self, capital_array: 'np.ndarray', equity_array: 'np.ndarray',
                                     i: int, trade_state: Dict[str, Any], current_price: float):
        """更新账户状态（使用预分配的numpy数组，避免DataFrame .loc开销）"""
        if trade_state['position'] != 0:
            position_value = abs(trade_state['shares'] * current_price)
            if trade_state['position'] > 0:
                trade_state['current_equity'] = trade_state['current_capital'] + position_value
            else:
                trade_state['current_equity'] = trade_state['current_capital'] - position_value
        else:
            trade_state['current_equity'] = trade_state['current_capital']

        if capital_array is not None:
            capital_array[i] = float(trade_state['current_capital'])
            equity_array[i] = float(trade_state['current_equity'])



    def _calculate_unified_risk_metrics(self, results: pd.DataFrame,
                                        benchmark_data: Optional[pd.DataFrame] = None) -> UnifiedRiskMetrics:
        """计算统一风险指标"""
        try:
            t_metrics_start = time.perf_counter()
            self.logger.info("[风险指标] 开始计算...")
            if results is None or results.empty or 'returns' not in results.columns:
                return self._empty_risk_metrics('empty_or_missing_returns')

            # 强化数据类型检查和转换
            self.logger.debug("开始风险指标计算，检查数据类型...")

            # 确保关键列的数据类型正确
            for col in ['returns', 'equity', 'capital']:
                if col in results.columns:
                    if results[col].dtype == 'object':
                        self.logger.warning(f"列 {col} 为object类型，强制转换为float64")
                        results[col] = pd.to_numeric(results[col], errors='coerce').astype('float64')
                    elif results[col].dtype not in ['float64', 'float32', 'int64', 'int32']:
                        self.logger.warning(f"列 {col} 类型为 {results[col].dtype}，转换为float64")
                        results[col] = results[col].astype('float64')

            _raw_returns = pd.to_numeric(results['returns'], errors='coerce')
            _dropped_returns = int((~np.isfinite(_raw_returns.astype(float))).sum())
            _equity_bad = 0
            if 'equity' in results.columns:
                _eq_raw = pd.to_numeric(results['equity'], errors='coerce')
                _equity_bad = int((~np.isfinite(_eq_raw.astype(float))).sum())
            returns = _raw_returns.dropna()
            returns = returns[np.isfinite(returns.astype(float))]
            if len(returns) == 0:
                return self._empty_risk_metrics('no_finite_returns')

            # 确保returns是float64类型的numpy数组
            returns = returns.astype('float64')
            self.logger.debug(f"Returns数据类型: {returns.dtype}, 长度: {len(returns)}")

            # 基础收益指标 - 添加详细错误处理
            try:
                equity_values = results['equity'].astype('float64')
                # Geometric annualisation via core.risk_metrics (single
                # source). total_return from the return series includes the
                # first bar vs initial capital; equity[0] is already after
                # bar 1, so last/first would silently drop it.
                total_return = _rm.total_return(returns.values)
                annualized_return = _rm.annualized_return(returns.values)
                volatility = _rm.volatility(returns.values)

                self.logger.debug(f"基础指标计算完成 - 总收益: {total_return:.6f}, 年化收益: {annualized_return:.6f}, 波动率: {volatility:.6f}")
            except Exception as e:
                self.logger.error(f"基础收益指标计算失败: {e}, returns类型: {returns.dtype}, equity类型: {results['equity'].dtype}")
                raise ValueError(f"基础收益指标计算错误: {e}")

            # 风险调整收益指标
            risk_free_rate = 0.02
            sharpe_ratio = _rm.sharpe_ratio(returns.values, risk_free_rate)

            # 下行风险指标 - 添加类型安全处理
            try:
                # Downside deviation over ALL bars (not only down days).
                downside_deviation = _rm.downside_deviation(
                    returns.values, target=risk_free_rate / 252)
                sortino_ratio = _rm.sortino_ratio(returns.values, risk_free_rate)

                self.logger.debug(f"下行风险指标计算完成 - 下行偏差: {downside_deviation:.6f}, Sortino比率: {sortino_ratio:.6f}")
            except Exception as e:
                self.logger.error(f"下行风险指标计算失败: {e}")
                downside_deviation = None
                sortino_ratio = None

            drawdown = pd.Series(0.0, index=returns.index); max_drawdown = 0.0
            try:
                # Peak seeded with starting equity: first-bar loss counts.
                drawdown = pd.Series(
                    _rm.drawdown_series(returns.values), index=returns.index)
                max_drawdown = _rm.max_drawdown(returns.values)

                self.logger.debug(f"最大回撤计算完成: {max_drawdown:.6f}")
            except Exception as e:
                self.logger.error(f"最大回撤计算失败: {e}")
                max_drawdown = None
            max_drawdown_duration = self._calculate_max_drawdown_duration(
                drawdown)

            # Calmar比率
            calmar_ratio = _rm.calmar_ratio(returns.values)

            var_95=cvar_95=var_99=cvar_99=None
            try:
                # Signed VaR: -percentile (all-gain sample => negative,
                # never abs() into a fabricated loss).
                var_95, cvar_95 = _rm.var_cvar(returns.values, 0.95)
                var_99, cvar_99 = _rm.var_cvar(returns.values, 0.99)

                self.logger.debug(f"VaR计算完成 - VaR95: {var_95:.6f}, VaR99: {var_99:.6f}")
            except Exception as e:
                self.logger.error(f"VaR计算失败: {e}")


            # 高阶矩:样本不足/常数收益未定义返None不填0冒充实测
            skewness = float(stats.skew(returns)) if len(returns) > 2 else None
            kurtosis = float(stats.kurtosis(returns)) if len(returns) > 2 else None
            _moment_bad = (skewness is None or kurtosis is None
                           or not np.isfinite(skewness) or not np.isfinite(kurtosis))
            if skewness is not None and not np.isfinite(skewness):
                skewness = None
            if kurtosis is not None and not np.isfinite(kurtosis):
                kurtosis = None

            # Omega比率
            omega_ratio = self._calculate_omega_ratio(returns, 0)
            _ratio_bad = False
            if sortino_ratio is not None and not np.isfinite(sortino_ratio):
                sortino_ratio = None; _ratio_bad = True
            if calmar_ratio is not None and not np.isfinite(calmar_ratio):
                calmar_ratio = None; _ratio_bad = True
            if omega_ratio is not None and not np.isfinite(omega_ratio):
                omega_ratio = None; _ratio_bad = True

            # 尾部风险指标
            tail_ratio = self._calculate_tail_ratio(returns)
            common_sense_ratio = self._calculate_common_sense_ratio(
                returns, tail_ratio)

            # 交易统计
            trade_stats = self._calculate_trade_statistics()

            # 相对指标（如果有基准数据）
            beta = alpha = tracking_error = information_ratio = treynor_ratio = None
            upside_capture = downside_capture = None  # 无基准未计算,不零填充

            _bench_bad = False
            if benchmark_data is not None:
                benchmark_returns = self._extract_benchmark_returns(
                    benchmark_data, results.index)
                if benchmark_returns is None:
                    _bench_bad = True
                elif benchmark_returns is not None:
                    _bf = benchmark_returns[np.isfinite(benchmark_returns.astype(float))]
                    if len(_bf) != len(benchmark_returns):
                        _bench_bad = True
                    benchmark_returns = _bf
                    # 覆盖率门:共同样本<20或覆盖<80%相对指标未评估/降级,
                    # 极小重叠不得生成看似正常beta/alpha
                    if len(benchmark_returns) < 20 or len(benchmark_returns) < 0.8 * len(returns):
                        _bench_bad = True
                    if len(benchmark_returns) < 20:
                        beta = alpha = tracking_error = information_ratio = None
                        treynor_ratio = upside_capture = downside_capture = None
                    else:
                        (beta, alpha, tracking_error, information_ratio, treynor_ratio,
                         upside_capture, downside_capture) = self._calculate_relative_metrics(
                            returns, benchmark_returns, risk_free_rate)
                        if any(v is not None and not np.isfinite(v) for v in
                               (beta, alpha, tracking_error, information_ratio)):
                            beta = alpha = tracking_error = information_ratio = None
                            _bench_bad = True
                        if beta is None and tracking_error is None:
                            _bench_bad = True

            t_metrics = time.perf_counter() - t_metrics_start
            self.logger.info(f"[风险指标] 完成 | 耗时={t_metrics:.4f}s | trades={len(self.trades)} | win_rate={trade_stats.get('win_rate')} | final_equity={equity_values.iloc[-1]:.2f}")
            return UnifiedRiskMetrics(
                total_return=total_return,
                annualized_return=annualized_return,
                volatility=volatility,
                sharpe_ratio=sharpe_ratio,
                sortino_ratio=sortino_ratio,
                calmar_ratio=calmar_ratio,
                omega_ratio=omega_ratio,
                max_drawdown=max_drawdown,
                max_drawdown_duration=max_drawdown_duration,
                var_95=var_95,
                var_99=var_99,
                cvar_95=cvar_95,
                cvar_99=cvar_99,
                skewness=skewness,
                kurtosis=kurtosis,
                beta=beta,
                alpha=alpha,
                tracking_error=tracking_error,
                information_ratio=information_ratio,
                treynor_ratio=treynor_ratio,
                downside_deviation=downside_deviation,
                upside_capture=upside_capture,
                downside_capture=downside_capture,
                tail_ratio=tail_ratio,
                common_sense_ratio=common_sense_ratio,
                win_rate=trade_stats.get('win_rate'),
                profit_factor=trade_stats.get('profit_factor'),
                recovery_factor=trade_stats.get('recovery_factor'),
                metrics_status=('degraded' if (_dropped_returns or _equity_bad or _bench_bad or _moment_bad or _ratio_bad or trade_stats.get('nonfinite_profits')) else 'ok'),
                metrics_error=(f'dropped_nonfinite_returns={_dropped_returns},nonfinite_equity={_equity_bad},benchmark_degraded={_bench_bad},moment_undefined={_moment_bad},nonfinite_profits={trade_stats.get("nonfinite_profits", 0)}'
                               if (_dropped_returns or _equity_bad or _bench_bad or _moment_bad or trade_stats.get('nonfinite_profits')) else None)
            )

        except Exception as e:
            self.logger.error(f"计算风险指标失败: {e}")
            return self._empty_risk_metrics(str(e))

    def _calculate_max_drawdown_duration(self, drawdown: pd.Series):
        """计算最大回撤持续期（向量化版本）"""
        try:
            if drawdown is None or len(drawdown) == 0 or not np.isfinite(drawdown.astype(float)).all():
                return None
            is_dd = drawdown < 0
            if not is_dd.any():
                return 0
            groups = (~is_dd).cumsum()
            durations = is_dd.groupby(groups).sum()
            return int(durations.max())
        except (ValueError, TypeError, ZeroDivisionError) as e:
            logger.error(f'_calculate_max_drawdown_duration执行失败: {e}')
            return None

    def _calculate_omega_ratio(self, returns: pd.Series, threshold: float) -> float:
        """计算Omega比率"""
        try:
            excess_returns = returns - threshold
            positive_returns = excess_returns[excess_returns > 0].sum()
            negative_returns = abs(excess_returns[excess_returns < 0].sum())

            return positive_returns / negative_returns if negative_returns != 0 else None
        except (ValueError, TypeError, ZeroDivisionError) as e:
            logger.error(f'_calculate_omega_ratio执行失败: {e}')
            return None

    def _calculate_tail_ratio(self, returns: pd.Series) -> float:
        """计算尾部比率"""
        try:
            returns_array = np.array(returns, dtype=np.float64)
            top_5_pct = float(np.percentile(returns_array, 95))
            bottom_5_pct = float(np.percentile(returns_array, 5))

            return abs(top_5_pct / bottom_5_pct) if bottom_5_pct != 0 else None
        except (ValueError, TypeError, ZeroDivisionError) as e:
            logger.error(f'_calculate_tail_ratio执行失败: {e}')
            return None

    def _calculate_common_sense_ratio(self, returns: pd.Series, tail_ratio: float) -> float:
        """计算常识比率"""
        try:
            return tail_ratio * (1 + returns.mean()) if tail_ratio else None
        except (ValueError, TypeError, ZeroDivisionError) as e:
            logger.error(f'_calculate_common_sense_ratio执行失败: {e}')
            return None

    def _extract_benchmark_returns(self, benchmark_data: pd.DataFrame,
                                   target_index: pd.Index) -> Optional[pd.Series]:
        """提取基准收益率"""
        try:
            _bd = benchmark_data[~benchmark_data.index.duplicated(keep='last')].sort_index()
            if 'close' in _bd.columns:
                _bc = pd.to_numeric(_bd['close'], errors='coerce')
                _bc = _bc.where(np.isfinite(_bc.astype(float)) & (_bc > 0))
                # 先算收益再丢无效:跨缺失区间的收益变NaN被丢,不归到下一日
                benchmark_returns = _bc.pct_change().dropna()
                benchmark_returns = benchmark_returns[np.isfinite(benchmark_returns.astype(float))]
            elif 'returns' in benchmark_data.columns:
                benchmark_returns = pd.to_numeric(_bd['returns'], errors='coerce').dropna()
                benchmark_returns = benchmark_returns[np.isfinite(benchmark_returns.astype(float))]
            else:
                return None

            # 对齐时间索引
            common_dates = target_index.intersection(benchmark_returns.index)
            if len(common_dates) > 0:
                return benchmark_returns.loc[common_dates]

            return None
        except Exception as e:
            logger.error(f'_extract_benchmark_returns执行失败: {e}')
            return None

    def _calculate_relative_metrics(self, returns: pd.Series, benchmark_returns: pd.Series,
                                    risk_free_rate: float) -> Tuple[float, float, float, float, float, float, float]:
        """计算相对指标"""
        try:
            # 对齐数据
            common_dates = returns.index.intersection(benchmark_returns.index)
            if len(common_dates) < 20:
                return None, None, None, None, None, None, None

            aligned_returns = returns.loc[common_dates]
            aligned_benchmark = benchmark_returns.loc[common_dates]

            # 计算超额收益
            excess_returns = aligned_returns - risk_free_rate / 252
            excess_benchmark = aligned_benchmark - risk_free_rate / 252

            # Beta和Alpha - 添加类型安全处理
            try:
                excess_returns_array = np.array(excess_returns, dtype=np.float64)
                excess_benchmark_array = np.array(excess_benchmark, dtype=np.float64)

                # Matching ddof (was cov ddof=1 / var ddof=0, inflating
                # beta by n/(n-1)).
                beta, alpha_annual = _rm.beta_alpha(
                    aligned_returns.values, aligned_benchmark.values,
                    risk_free_rate)
                alpha = alpha_annual / 252

                self.logger.debug(f"Beta和Alpha计算完成 - Beta: {beta:.6f}, Alpha: {alpha:.6f}")
            except Exception as e:
                self.logger.error(f"Beta和Alpha计算失败: {e}")
                beta = None
                alpha = None
            alpha = alpha * 252 if alpha is not None else None  # 年化

            # 跟踪误差 - 添加类型安全处理
            try:
                tracking_diff = (aligned_returns - aligned_benchmark).astype('float64')
                tracking_error = float(tracking_diff.std()) * np.sqrt(252)

                # 信息比率
                excess_return = float(aligned_returns.mean()) - float(aligned_benchmark.mean())
                information_ratio = safe_divide(excess_return * 252, tracking_error, None)

                self.logger.debug(f"跟踪误差和信息比率计算完成 - 跟踪误差: {tracking_error:.6f}, 信息比率: {information_ratio:.6f}")
            except Exception as e:
                self.logger.error(f"跟踪误差计算失败: {e}")
                tracking_error = None
                information_ratio = None

            # Treynor比率
            treynor_ratio = safe_divide(aligned_returns.mean() * 252 - risk_free_rate, beta, None) if beta else None

            # 上行/下行捕获率
            up_market = aligned_benchmark > 0
            down_market = aligned_benchmark < 0

            upside_capture = None
            downside_capture = None

            if up_market.sum() > 0:
                upside_capture = safe_divide(
                    aligned_returns[up_market].mean(),
                    aligned_benchmark[up_market].mean(),
                    None
                )

            if down_market.sum() > 0:
                downside_capture = safe_divide(
                    aligned_returns[down_market].mean(),
                    aligned_benchmark[down_market].mean(),
                    None
                )

            return beta, alpha, tracking_error, information_ratio, treynor_ratio, upside_capture, downside_capture

        except Exception as e:
            self.logger.error(f"计算相对指标失败: {e}")
            return None, None, None, None, None, None, None

    def _calculate_trade_statistics(self) -> Dict[str, float]:
        """计算交易统计（向量化版本）"""
        try:
            if not self.trades:
                return {'win_rate': None, 'profit_factor': None, 'recovery_factor': None}

            # 部分平仓切片按同一开仓合并为一笔 round-trip 再算胜率,
            # 否则一笔被参与率切 N 片计 N 次胜负扭曲 win_rate;
            # 未平完(无 exit_date 的开仓行)不计入
            # 按 trade_id 合并(迭代109:同日同价同向独立round-trip此前
            # 键碰撞并成一笔);残仓未平完的组不提前计数
            _groups = {}
            for t in self.trades:
                if 'trade_profit' not in t or not t.get('exit_date'):
                    continue
                _k = ('id', t['trade_id']) if t.get('trade_id') is not None else \
                    ('legacy', str(t.get('entry_date')), t.get('entry_price'),
                     t.get('position'), t.get('direction'))
                _g = _groups.setdefault(_k, {'profit': 0.0, 'closed': False})
                _g['profit'] += float(t['trade_profit'])
                if not t.get('partial_close'):
                    _g['closed'] = True
            profits = np.array([g['profit'] for g in _groups.values()
                                if g['closed']], dtype=float)
            _nonfinite_profits = int((~np.isfinite(profits)).sum())
            profits = profits[np.isfinite(profits)]

            if len(profits) == 0:
                return {'win_rate': None, 'profit_factor': None,
                        'recovery_factor': None,
                        'nonfinite_profits': _nonfinite_profits}

            win_mask = profits > 0
            loss_mask = profits < 0

            win_rate = safe_divide(win_mask.sum(), len(profits), 0.0)

            total_profit = profits[win_mask].sum()
            total_loss = abs(profits[loss_mask].sum())
            # 无亏损profit factor未定义返None,inf毒化JSON/排序/选优
            profit_factor = None if total_loss == 0 else safe_divide(total_profit, total_loss, None)

            if self.results is not None and 'returns' in self.results.columns and len(self.results):
                # recovery与主指标同口径:收益序列含首bar,非有限不压缩时间
                _r = pd.to_numeric(self.results['returns'], errors='coerce').astype(float)
                if np.isfinite(_r).all():
                    total_return = float(np.prod(1.0 + _r.values) - 1.0)
                    max_dd = abs(_rm.max_drawdown(_r.values))
                    recovery_factor = (safe_divide(total_return, max_dd, None)
                                       if max_dd else None)
                else:
                    recovery_factor = None
            else:
                recovery_factor = None

            return {
                'win_rate': win_rate,
                'profit_factor': profit_factor,
                'recovery_factor': recovery_factor,
                'nonfinite_profits': _nonfinite_profits
            }

        except Exception as e:
            self.logger.error(f"计算交易统计失败: {e}")
            return {'win_rate': None, 'profit_factor': None, 'recovery_factor': None}

    def _calculate_max_drawdown_from_equity(self, equity: pd.Series):
        """从权益曲线计算最大回撤; 空/非有限/异常返 None 不冒充零回撤"""
        try:
            eq=equity.astype(float); eq=eq[np.isfinite(eq)]
            if eq.empty: return None
            running_max = eq.cummax().replace(0,np.nan)
            drawdown = (eq - running_max) / running_max
            v=abs(drawdown.min()); return float(v) if np.isfinite(v) else None
        except (ValueError, TypeError, ZeroDivisionError) as e:
            logger.error(f'_calculate_max_drawdown_from_equity执行失败: {e}')
            return None

    def _empty_risk_metrics(self, error: str = 'no_returns') -> UnifiedRiskMetrics:
        return UnifiedRiskMetrics(metrics_status='failed', metrics_error=error)

    def get_metrics_summary(self) -> Dict[str, Any]:
        """获取指标摘要（数值格式）"""
        if getattr(self, '_disposed', False) or self.metrics is None:
            return {}

        return {
            'total_return': self.metrics.total_return,
            'annualized_return': self.metrics.annualized_return,
            'volatility': self.metrics.volatility,
            'sharpe_ratio': self.metrics.sharpe_ratio,
            'sortino_ratio': self.metrics.sortino_ratio,
            'calmar_ratio': self.metrics.calmar_ratio,
            'max_drawdown': self.metrics.max_drawdown,
            'max_drawdown_duration': self.metrics.max_drawdown_duration,
            'win_rate': self.metrics.win_rate,
            'profit_factor': self.metrics.profit_factor,
            'var_95': self.metrics.var_95,
            'cvar_95': self.metrics.cvar_95,
        }

    def dispose(self) -> bool:
        """释放资源 (HVD-241-P0-C-3, R78 4 链标准)

        Why: 宿主1 (L248 创建 risk_manager) 无任何清理方法 → 回测任务级资源
             随引擎 GC 不保证即时释放 (R241-C 子智能体 100% 确认)
        Fix: 幂等短路 + 释放 risk_manager + 清空优化引擎引用; 失败仅 warning (R8 #7)
        TDD: tests/test_r241_p0c_dispose_chains_tools_cache.py T08
        """
        if getattr(self, '_disposed', False):
            return True
        try:
            if getattr(self, 'risk_manager', None) is not None:
                if hasattr(self.risk_manager, 'dispose') and self.risk_manager.dispose() is False:
                    raise RuntimeError('risk_manager dispose未确认')
                self.risk_manager = None
            for attr in ('vectorized_engine',):
                if hasattr(self, attr):
                    setattr(self, attr, None)
            self._disposed = True
            self.logger.info("UnifiedBacktestEngine disposed"); return True
        except Exception as e:
            self.logger.warning(f"UnifiedBacktestEngine dispose 失败: {e}"); return False

# 便利函数


def create_unified_backtest_engine(level: str = "professional", use_vectorized_engine: bool = False,
                                   auto_select_engine: bool = True) -> UnifiedBacktestEngine:
    """
    创建统一回测引擎

    Args:
        level: 回测级别 ("basic", "professional", "institutional", "investment_bank")
        use_vectorized_engine: 是否使用向量化引擎（默认False: 向量化核
            不执行 RiskManager 风控, 默认标准引擎; 显式启用且风控开启
            时仍会降级改标准引擎并标注）
        auto_select_engine: 是否自动选择最优引擎（默认True，智能选择）

    Returns:
        UnifiedBacktestEngine实例
    """
    level_map = {
        "basic": BacktestLevel.BASIC,
        "professional": BacktestLevel.PROFESSIONAL,
        "institutional": BacktestLevel.INSTITUTIONAL,
        "investment_bank": BacktestLevel.INVESTMENT_BANK
    }

    backtest_level = level_map.get(str(level).lower())
    if backtest_level is None: raise ValueError(f'未知backtest level: {level!r}')
    return UnifiedBacktestEngine(
        backtest_level=backtest_level,
        use_vectorized_engine=use_vectorized_engine,
        auto_select_engine=auto_select_engine
    )


class PortfolioBacktestEngine:
    """组合回测引擎 - 整合到统一回测系统"""

    def __init__(self, backtest_level: BacktestLevel = BacktestLevel.PROFESSIONAL):
        self.backtest_level = _coerce_enum_level(
            backtest_level, BacktestLevel, 'backtest_level')
        self.logger = logger

    def run_portfolio_backtest(self, portfolio_data: Dict[str, pd.DataFrame],
                               weights: Dict[str, float],
                               rebalance_frequency: str = 'M',
                               initial_capital: float = 1000000,
                               cost_model=None,
                               commission_pct: float = None,
                               slippage_pct: float = None,
                               min_commission: float = None,
                               stamp_tax_pct: float = None,
                               transfer_fee_pct: float = None) -> Dict[str, Any]:
        """
        运行组合回测 (含全成本: 按再平衡换手扣佣金/最低佣金/印花税/
        过户费/滑点, 结果 costs_included=True)。

        再平衡在 bar 收盘按目标权重调仓; 停牌/未上市(对齐后无真实
        bar)/涨停买/跌停卖的标的跳过该笔调仓并计数。代码无法识别
        或缺 prev_close/量等门控数据时该标的标注未门控, 不假装已门控。

        Args:
            portfolio_data: 组合股票数据字典
            weights: 股票权重字典
            rebalance_frequency: 再平衡频率 ('D', 'M', 'Q', 'BH')
            initial_capital: 初始资金
            cost_model: CostModel; 缺省用默认成本模型(不再零成本)

        Returns:
            包含组合回测结果的字典
        """
        # Q12: validate weights at the door -- each in [0,1], sum<=1
        # (remainder is cash; >1 is unmodelled leverage), no unknown
        # tickers silently dropped.
        import math as _math
        if not portfolio_data:
            raise ValueError("portfolio_data 为空")
        # B10: portfolio engine has no lot/T+1 accounting; intraday
        # bars would allow same-day round trips. Fail closed.
        # 每标的 index 与全部时间列逐行互核:未来 date 列(2099)与
        # index 冲突不得被忽略,numeric YYYYMMDD 严格解析不变1970
        def _parse_axis(_vals, _sym, _name):
            import datetime as _dt
            _out = []
            for _v in _vals:
                if isinstance(_v, bool) or _v is None:
                    raise ValueError(f"组合回测时间非法({_sym}/{_name}): {_v!r}")
                if isinstance(_v, pd.Timestamp):
                    if pd.isna(_v):
                        raise ValueError(f"组合回测时间NaT({_sym}/{_name})拒绝")
                    _out.append(_v); continue
                if isinstance(_v, _dt.datetime):
                    _out.append(pd.Timestamp(_v)); continue
                if isinstance(_v, _dt.date):
                    _out.append(pd.Timestamp(_v)); continue
                if isinstance(_v, (int, float)) or type(_v).__module__.startswith('numpy'):
                    _f = float(_v)
                    _s = str(int(_f)) if _f == int(_f) else ''
                    try:
                        if len(_s) == 8:
                            _out.append(pd.Timestamp(_dt.datetime.strptime(_s, '%Y%m%d')))
                        elif len(_s) == 14:
                            _out.append(pd.Timestamp(_dt.datetime.strptime(_s, '%Y%m%d%H%M%S')))
                        else:
                            raise ValueError('numeric日期须YYYYMMDD')
                    except ValueError as _e:
                        raise ValueError(f"组合回测时间非法({_sym}/{_name}): {_v!r}") from _e
                    continue
                _s = str(_v).strip()
                if _s.isdigit() and len(_s) in (8, 14):
                    _out.append(_parse_axis([int(_s)], _sym, _name)[0]); continue
                _ts = pd.to_datetime(_s, errors='coerce')
                if pd.isna(_ts):
                    raise ValueError(f"组合回测时间不可解析({_sym}/{_name}): {_v!r}")
                _out.append(pd.Timestamp(_ts))
            try:
                return pd.DatetimeIndex(_out)
            except Exception as _e:
                raise ValueError(f"组合回测时间时区混杂({_sym}/{_name})拒绝: {_e}") from _e
        _today = pd.Timestamp.now().normalize()
        for _sym, _df in portfolio_data.items():
            _axes = [('index', _parse_axis(list(_df.index), _sym, 'index'))]
            for _tc in ('date', 'datetime', 'timestamp', 'time', 'trade_date'):
                if _tc in _df.columns:
                    _axes.append((_tc, _parse_axis(list(_df[_tc]), _sym, _tc)))
            for _name, _times in _axes:
                if _times.isna().any() or not _times.is_monotonic_increasing:
                    raise ValueError(f"组合回测时间乱序/NaT({_sym}/{_name})拒绝")
                _naive = _times.tz_convert('UTC').tz_localize(None) \
                    if _times.tz is not None else _times
                if (_naive.normalize() > _today).any():
                    raise ValueError(f'组合回测含未来bar({_sym}/{_name})拒绝')
            _days = _axes[0][1].normalize()
            if _days.duplicated().any():
                raise ValueError(
                    f"组合回测不支持日内K线({_sym}同日多根bar): "
                    "无T+1批次账本, 请用日线数据")
            for _name, _times in _axes[1:]:
                _a, _b = _axes[0][1], _times
                if (_a.tz is None) != (_b.tz is None):
                    raise ValueError(f"组合回测时间轴时区冲突({_sym}/index vs {_name})拒绝")
                _an = _a.tz_convert('UTC').tz_localize(None) if _a.tz is not None else _a
                _bn = _b.tz_convert('UTC').tz_localize(None) if _b.tz is not None else _b
                if (_an.normalize() != _bn.normalize()).any():
                    raise ValueError(f"组合回测时间轴冲突({_sym}/index vs {_name})拒绝")
                _a_day = bool((_an == _an.normalize()).all()) if len(_an) else True
                _b_day = bool((_bn == _bn.normalize()).all()) if len(_bn) else True
                if not _a_day and not _b_day and bool(
                        (abs((_an - _bn).total_seconds()) > 1).any()):
                    raise ValueError(f"组合回测时间轴冲突({_sym}/index vs {_name})拒绝")
            # 时间列之间同样互核(不只对 index)
            for _i in range(1, len(_axes)):
                for _j in range(_i + 1, len(_axes)):
                    _a, _b = _axes[_i][1], _axes[_j][1]
                    if (_a.tz is None) != (_b.tz is None) or \
                            (_a.normalize() != _b.normalize()).any():
                        raise ValueError(
                            f"组合回测时间轴冲突({_sym}/{_axes[_i][0]} vs {_axes[_j][0]})拒绝")
        def _canon(_c):
            _s=str(_c).strip().upper(); _s=_s.split('.')[0]
            for _p in ('SH','SZ','BJ'):
                if _s.startswith(_p) and _s[2:].isdigit(): _s=_s[2:]
            return _s
        _canons=[_canon(_c) for _c in portfolio_data]
        if len(set(_canons))!=len(_canons) or any(not _c for _c in _canons):
            raise ValueError('组合标的规范化后重复/空,拒绝重复计入')
        for _sym,_df in portfolio_data.items():
            for _idc in ('symbol','code','stock_code','ts_code'):
                if _idc in _df.columns:
                    _raw=_df[_idc]; _ids=_raw.astype(str).str.strip()
                    if _raw.isna().any() or (_ids=='').any() or _ids.str.lower().isin(('nan','none','<na>')).any():
                        raise ValueError(f'组合身份列{_idc}含空行({_sym})拒绝')
                    from core.symbol_identity import symbols_match as _sm170, identity_conflict as _ic170
                    if _ic170(list(_ids)) or not all(_sm170(_v,_sym) for _v in _ids):
                        raise ValueError(f'组合内层身份与key冲突({_sym}/{_idc})拒绝')
        _unknown = set(weights) - set(portfolio_data)
        if _unknown:
            raise ValueError(f"weights 含 portfolio_data 外标的: {_unknown}")
        for _k, _w in weights.items():
            if isinstance(_w,(bool,str)) or not _math.isfinite(float(_w)) or not (0.0 <= float(_w) <= 1.0):
                raise ValueError(f"weight[{_k}] must be in [0,1]: {_w!r}")
        _wsum = float(sum(float(w) for w in weights.values()))
        if _wsum <= 0 or _wsum > 1.0 + 1e-9:
            raise ValueError(f"weights sum must be in (0,1]: {_wsum}")
        if rebalance_frequency not in ('D','M','Q','BH'):
            raise ValueError(f"rebalance_frequency must be D/M/Q/BH: {rebalance_frequency!r}")
        if isinstance(initial_capital,bool) or not _math.isfinite(float(initial_capital)) or float(initial_capital)<=0:
            raise ValueError(f"initial_capital must be positive finite: {initial_capital!r}")
        # 并集对齐物化预算:N x T_union x 列数,防不重叠日期放大OOM
        _union = None
        for _df in portfolio_data.values():
            _union = _df.index if _union is None else _union.union(_df.index)
        _cells = len(portfolio_data) * (len(_union) if _union is not None else 0) \
            * max((len(_df.columns) for _df in portfolio_data.values()), default=0)
        if _cells > 40_000_000:
            raise ValueError(f"组合对齐物化超预算 cells={_cells}>40000000,请拆分标的/区间")
        cm = resolve_cost_model(
            cost_model, commission_pct=commission_pct,
            slippage_pct=slippage_pct, min_commission=min_commission,
            stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct)
        try:
            self.logger.info(f"开始组合回测 - 股票数: {len(portfolio_data)}")

            aligned_data = self._align_portfolio_data(portfolio_data)
            sim = self._simulate_portfolio(
                aligned_data, weights, rebalance_frequency,
                float(initial_capital), cm)
            portfolio_returns = sim['returns']

            result = pd.DataFrame({
                'portfolio_returns': portfolio_returns,
                'cumulative_returns': (1 + portfolio_returns).cumprod() - 1,
                'portfolio_value': sim['equity'],
                'costs': sim['costs_by_bar'],
                'turnover': sim['turnover_by_bar'],
            })
            for stock, weight in weights.items():
                if stock in aligned_data:
                    result[f'{stock}_weight'] = weight
                    result[f'{stock}_returns'] = aligned_data[stock]['returns']

            portfolio_metrics = self._calculate_portfolio_metrics(
                portfolio_returns)
            self.logger.info("组合回测完成")
            return {
                'portfolio_result': result,
                'portfolio_metrics': portfolio_metrics,
                'individual_data': aligned_data,
                'weights': dict(weights),
                'costs_included': True,
                'cost_model': cm.to_dict(),
                'total_costs': sim['total_costs'],
                'cost_breakdown': sim['cost_breakdown'],
                'total_turnover_value': sim['total_turnover_value'],
                'turnover_ratio': sim['turnover_ratio'],
                'gated_rebalance_trades': sim['gated_trades'],
                'tradability_gated': sim['tradability_gated'],
                'ungated_symbols': sim['ungated_symbols'],
                'dropped_symbols': sim['dropped_symbols'],
                'stale_bars': sim['stale_bars'],
                'unfilled_trades': sim['unfilled_trades'],
                'cash_shrunk_trades': sim['cash_shrunk_trades'],
                'degraded': sim['degraded'],
                'warnings': sim['warnings'],
                'final_equity': float(sim['equity'].iloc[-1])
                if len(sim['equity']) else float(initial_capital),
            }
        except Exception as e:
            self.logger.error(f"组合回测失败: {e}")
            raise

    def _simulate_portfolio(self, aligned_data, weights,
                            rebalance_frequency, initial_capital, cm):
        """逐 bar 持仓模拟: 收盘估值, 再平衡 bar 收盘调仓扣全成本。

        旧实现是权重*收益的零成本加权(无换手概念); 现按真实持仓
        股数调仓: 卖出付印花税, 每笔付最低佣金, 买卖价含滑点。
        A股代码按板块整手, 非A股代码用分数股。"""
        from core.cost_model import lot_for_code
        from core.quant_rules import infer_market, parse_is_st, tradeability
        symbols = list(aligned_data.keys())
        index = None
        for d in aligned_data.values():
            index = d.index if index is None else index.union(d.index)
        index = index.sort_values()
        closes, present, volumes, statuses, prev_closes, is_sts = {}, {}, {}, {}, {}, {}
        for s in symbols:
            d = aligned_data[s].reindex(index)
            closes[s] = (d['close'].astype(float) if 'close' in d.columns
                         else pd.Series(np.nan, index=index))
            present[s] = (d['_present'].fillna(False).astype(bool)
                          if '_present' in d.columns
                          else pd.Series(True, index=index))
            volumes[s] = d['volume'] if 'volume' in d.columns else None
            statuses[s] = (d['tradestatus']
                           if 'tradestatus' in d.columns else None)
            _pc = next((c for c in ('prev_close', 'pre_close')
                        if c in d.columns), None)
            prev_closes[s] = d[_pc] if _pc else None
            is_sts[s] = d['is_st'] if 'is_st' in d.columns else None
        # 热循环预计算:此前每bar每标的 volumes.notna().any() 全序列扫描
        # O(T^2*N) 且 .iloc 标量索引;转 list 数组索引
        _has_vol = {s: (volumes[s] is not None and bool(volumes[s].notna().any())) for s in symbols}
        closes = {s: closes[s].tolist() for s in symbols}
        present = {s: present[s].tolist() for s in symbols}
        volumes = {s: (volumes[s].tolist() if volumes[s] is not None else None) for s in symbols}
        statuses = {s: (statuses[s].tolist() if statuses[s] is not None else None) for s in symbols}
        prev_closes = {s: (prev_closes[s].tolist() if prev_closes[s] is not None else None) for s in symbols}
        is_sts = {s: (is_sts[s].tolist() if is_sts[s] is not None else None) for s in symbols}
        # 再平衡 bar: D=每bar, M/Q=周期首bar, BH=仅首bar
        if rebalance_frequency == 'D':
            rebalance_bars = set(range(len(index)))
        elif rebalance_frequency == 'BH':
            rebalance_bars = {0} if len(index) else set()
        else:
            freq = 'ME' if rebalance_frequency == 'M' else 'QE'
            rebalance_bars = set()
            seen = set()
            periods = pd.Series(index).dt.to_period(
                'M' if freq == 'ME' else 'Q')
            for pos, per in enumerate(periods):
                if per not in seen:
                    seen.add(per)
                    rebalance_bars.add(pos)
        cash = float(initial_capital)
        holdings = {s: 0.0 for s in symbols}
        last_price = {}
        equity_vals, cost_vals, turnover_vals = [], [], []
        breakdown = {'commission': 0.0, 'stamp_tax': 0.0,
                     'transfer_fee': 0.0, 'slippage_cost': 0.0}
        gated_trades = 0
        ungated = set()
        unfilled_trades = 0
        cash_shrunk_trades = 0
        total_turnover_value = 0.0
        for pos, date in enumerate(index):
            for s in symbols:
                px = closes[s][pos]
                if pd.notna(px) and float(px) > 0:
                    last_price[s] = float(px)
            def _equity():
                return cash + sum(
                    holdings[s] * last_price.get(s, 0.0) for s in symbols)
            bar_cost = 0.0
            bar_turnover = 0.0
            if pos in rebalance_bars:
                equity_before = _equity()
                # 先卖后买, 释放现金; 门控逐笔判定
                desired = {}
                for s in symbols:
                    px = last_price.get(s)
                    target_w = float(weights.get(s, 0.0))
                    if px is None or px <= 0:
                        desired[s] = holdings[s]
                    else:
                        desired[s] = equity_before * target_w / px
                for side in ('sell', 'buy'):
                    for s in symbols:
                        px = last_price.get(s)
                        if px is None or px <= 0:
                            continue
                        delta = desired[s] - holdings[s]
                        if side == 'sell' and delta >= -1e-9:
                            continue
                        if side == 'buy' and delta <= 1e-9:
                            continue
                        is_buy = side == 'buy'
                        # --- 门控: 无真实bar/停牌/涨跌停跳过 ---
                        if not bool(present[s][pos]):
                            gated_trades += 1
                            continue
                        code = str(s).split('.')[0]
                        if infer_market(code) is None:
                            ungated.add(s)
                        else:
                            prev_close = None
                            if prev_closes[s] is not None and \
                                    pd.notna(prev_closes[s][pos]):
                                prev_close = float(
                                    prev_closes[s][pos])
                            elif pos > 0 and pd.notna(
                                    closes[s][pos - 1]):
                                prev_close = float(closes[s][pos - 1])
                            vol = None
                            if _has_vol[s]:
                                vol = (float(volumes[s][pos])
                                       if pd.notna(volumes[s][pos])
                                       else float('nan'))
                            status = (statuses[s][pos]
                                      if statuses[s] is not None else None)
                            is_st = parse_is_st(
                                is_sts[s][pos]
                                if is_sts[s] is not None else False)
                            if prev_close is None:
                                # 窗口首bar无昨收: 只查停牌; 非首bar
                                # 缺昨收才算门控数据缺失并标注
                                from core.quant_rules import is_suspended
                                if is_suspended(vol, status):
                                    gated_trades += 1
                                    continue
                                if pos > 0:
                                    ungated.add(s)
                            else:
                                tb = tradeability(
                                    code, px, prev_close, vol, status,
                                    is_st)
                                if (is_buy and not tb.can_buy) or \
                                        (not is_buy and not tb.can_sell):
                                    gated_trades += 1
                                    continue
                        qty = abs(delta)
                        if infer_market(code) is not None:
                            _ls, _lst = lot_for_code(code)
                            from core.cost_model import CostModel as _CM
                            _lot_cm = _CM(lot_size=_ls, lot_step=_lst)
                            if is_buy or desired[s] > 1e-9:
                                qty = float(_lot_cm.round_down_lot(qty))
                            # 清仓卖出允许零股全卖
                        if qty <= 0:
                            unfilled_trades += 1  # 整手买不起不静默
                            continue
                        if not is_buy:
                            qty = min(qty, holdings[s])
                        exec_px = cm.execution_price(px, is_buy=is_buy)
                        value = qty * exec_px
                        fees = cm.fees(value, is_sell=not is_buy, trade_date=date)
                        if is_buy:
                            # 现金不足(含费用)按可负担股数缩减
                            if value + fees.total > cash:
                                cash_shrunk_trades += 1
                                qty = float(cm.affordable_shares(cash, px)) \
                                    if hasattr(cm, 'affordable_shares') else qty
                                if infer_market(code) is not None:
                                    qty = float(_lot_cm.round_down_lot(qty))
                                if qty <= 0:
                                    unfilled_trades += 1
                                    continue
                                value = qty * exec_px
                                fees = cm.fees(value, is_sell=False, trade_date=date)
                            cash -= value + fees.total
                            holdings[s] += qty
                        else:
                            cash += value - fees.total
                            holdings[s] -= qty
                        bar_cost += fees.total + abs(exec_px - px) * qty
                        bar_turnover += value
                        breakdown['commission'] += fees.commission
                        breakdown['stamp_tax'] += fees.stamp_tax
                        breakdown['transfer_fee'] += fees.transfer_fee
                        breakdown['slippage_cost'] += \
                            abs(exec_px - px) * qty
            equity_vals.append(_equity())
            cost_vals.append(bar_cost)
            turnover_vals.append(bar_turnover)
            total_turnover_value += bar_turnover
        equity = pd.Series(equity_vals, index=index, dtype=float)
        returns = equity.pct_change()
        if len(equity):
            returns.iloc[0] = equity.iloc[0] / float(initial_capital) - 1.0
        returns = returns.fillna(0.0)
        warnings = []
        dropped_symbols = sorted(str(s) for s in symbols
                                 if float(weights.get(s, 0.0)) > 0 and s not in last_price)
        if dropped_symbols:
            warnings.append(f"标的无有效价格被丢弃(权重沉为现金,未重归一): {dropped_symbols}")
        _filled = {str(s): int(aligned_data[s].attrs.get('filled_bars', 0)) for s in symbols}
        stale_bars = {k: v for k, v in _filled.items() if v}
        if stale_bars:
            warnings.append(f"并集对齐前向填充陈旧估值bar数: {stale_bars}")
        _ronly = sorted(str(s) for s in symbols if aligned_data[s].attrs.get('returns_only_synthesized_close'))
        if _ronly:
            warnings.append(f"returns-only标的以合成价格序列模拟: {_ronly}")
        if unfilled_trades:
            warnings.append(f"{unfilled_trades} 笔调仓因整手/现金不足未成交")
        if cash_shrunk_trades:
            warnings.append(f"{cash_shrunk_trades} 笔买入因现金不足缩量")
        if ungated:
            warnings.append(
                f"再平衡门控未覆盖标的 {sorted(map(str, ungated))}: "
                "代码不可识别或缺 prev_close, 停牌/涨跌停未门控")
        if gated_trades:
            warnings.append(
                f"{gated_trades} 笔再平衡调仓被停牌/未上市/涨跌停门控跳过")
        mean_equity = float(equity.mean()) if len(equity) else 0.0
        return {
            'equity': equity, 'returns': returns,
            'costs_by_bar': pd.Series(cost_vals, index=index, dtype=float),
            'turnover_by_bar': pd.Series(
                turnover_vals, index=index, dtype=float),
            'total_costs': float(sum(breakdown.values())),
            'cost_breakdown': {k: float(v) for k, v in breakdown.items()},
            'total_turnover_value': float(total_turnover_value),
            'turnover_ratio': (float(total_turnover_value / mean_equity)
                               if mean_equity > 0 else 0.0),
            'gated_trades': int(gated_trades),
            'tradability_gated': not ungated,
            'ungated_symbols': sorted(map(str, ungated)),
            'dropped_symbols': dropped_symbols,
            'stale_bars': stale_bars,
            'unfilled_trades': int(unfilled_trades),
            'cash_shrunk_trades': int(cash_shrunk_trades),
            'degraded': bool(dropped_symbols or stale_bars or unfilled_trades or ungated or gated_trades or cash_shrunk_trades or _ronly or any(aligned_data[s].attrs.get('returns_nan_filled_zero') for s in symbols)),
            'warnings': warnings,
        }

    def _align_portfolio_data(self, portfolio_data: Dict[str, pd.DataFrame]) -> Dict[str, pd.DataFrame]:
        """Align on the UNION of dates with causal ffill (Q13).

        Intersection alignment silently truncated the portfolio to the
        shortest history (a late-listing stock erased earlier years
        for everyone). Union + forward-fill keeps every date; a stock
        not yet listed / suspended contributes 0 return on filled bars
        (price carried, never backfilled from the future)."""
        try:
            all_dates = None
            for data in portfolio_data.values():
                idx = data.index[~data.index.duplicated(keep='last')]
                all_dates = idx if all_dates is None else all_dates.union(idx)
            if all_dates is None or len(all_dates) == 0:
                raise ValueError("组合数据无日期")
            all_dates = all_dates.sort_values()
            aligned_data = {}
            for stock, data in portfolio_data.items():
                d = data[~data.index.duplicated(keep='last')].sort_index()
                filled = int((~all_dates.isin(d.index)).sum())
                if filled:
                    self.logger.warning(
                        f"{stock}: 并集对齐前向填充 {filled} 根缺失K线"
                        "(未上市/停牌期收益按0计)")
                _present = all_dates.isin(d.index)
                if 'close' in d.columns:
                    _cv = pd.to_numeric(d['close'], errors='coerce').reindex(all_dates)
                    _present = _present & (_cv.notna() & np.isfinite(_cv.astype(float)) & (_cv > 0)).fillna(False).values
                d = d.reindex(all_dates)
                d['_present'] = _present  # 真实bar且close有限>0: NaN bar不得按陈旧价成交
                d.attrs['filled_bars'] = int((~_present).sum())
                price_cols = [c for c in ('open', 'high', 'low', 'close')
                              if c in d.columns]
                if price_cols:
                    for _pc in price_cols:
                        _pv = pd.to_numeric(d[_pc], errors='coerce')
                        d[_pc] = _pv.where(np.isfinite(_pv.astype(float)) & (_pv > 0))
                    d[price_cols] = d[price_cols].ffill()
                if 'close' in d.columns:
                    # recompute on the aligned (ffilled) series so
                    # filled bars earn exactly 0, not a stale return
                    d['returns'] = d['close'].pct_change()
                elif 'returns' in d.columns:
                    _rv = pd.to_numeric(d['returns'], errors='coerce')
                    if (~np.isfinite(_rv.dropna().astype(float))).any() or (_rv.dropna() <= -1).any():
                        raise ValueError(f"股票 {stock} returns含非有限或<=-1非法收益")
                    _nan_ret = int(_rv.isna().sum())
                    if _nan_ret:
                        d.attrs['returns_nan_filled_zero'] = _nan_ret
                        self.logger.warning(f"股票 {stock} returns缺失{_nan_ret}格按0披露(非真实平盘)")
                    d['returns'] = _rv.fillna(0.0)
                    d['close'] = 100.0 * (1.0 + d['returns']).cumprod()
                    d.attrs['returns_only_synthesized_close'] = True
                else:
                    raise ValueError(f"股票 {stock} 缺少价格或收益率数据")
                aligned_data[stock] = d
            return aligned_data
        except Exception as e:
            self.logger.error(f"对齐组合数据失败: {e}")
            raise

    def _calculate_portfolio_returns(self, aligned_data: Dict[str, pd.DataFrame],
                                     weights: Dict[str, float],
                                     rebalance_frequency: str) -> pd.Series:
        """计算组合收益率"""
        try:
            # 获取所有股票的收益率
            returns_data = {}
            for stock, data in aligned_data.items():
                if stock in weights:
                    returns_data[stock] = data['returns']

            returns_df = pd.DataFrame(returns_data)

            # 根据再平衡频率计算组合收益
            if rebalance_frequency == 'D':  # 每日再平衡
                portfolio_returns = self._daily_rebalance(returns_df, weights)
            elif rebalance_frequency == 'M':  # 每月再平衡
                portfolio_returns = self._monthly_rebalance(
                    returns_df, weights)
            elif rebalance_frequency == 'Q':  # 每季度再平衡
                portfolio_returns = self._quarterly_rebalance(
                    returns_df, weights)
            else:  # 买入持有
                portfolio_returns = self._buy_and_hold(returns_df, weights)

            return portfolio_returns

        except Exception as e:
            self.logger.error(f"计算组合收益率失败: {e}")
            raise

    def _daily_rebalance(self, returns_df: pd.DataFrame, weights: Dict[str, float]) -> pd.Series:
        """每日再平衡"""
        weight_series = pd.Series(weights, dtype=float).reindex(returns_df.columns).fillna(0.0)
        if not np.isfinite(weight_series.values).all(): raise ValueError('组合权重非有限拒绝')
        _missing = int(returns_df.isna().sum().sum())
        if _missing: self.last_portfolio_missing_bars = _missing; self.logger.warning(f'组合缺失收益{_missing}格按0披露')
        return (returns_df.fillna(0.0) * weight_series).sum(axis=1)

    def _period_rebalance(self, returns_df: pd.DataFrame,
                          weights: Dict[str, float], freq: str) -> pd.Series:
        """Rebalance to target weights at each period start; weights DRIFT
        within the period (holdings grow at their own returns). The old
        implementation multiplied every bar by the target weights, which is
        daily rebalancing regardless of the stated frequency."""
        w = pd.Series(weights, dtype=float).reindex(returns_df.columns).fillna(0.0)
        if not np.isfinite(w.values).all(): raise ValueError('组合权重非有限拒绝')
        _missing=int(returns_df.isna().sum().sum())
        if _missing: self.last_portfolio_missing_bars=_missing; self.logger.warning(f'组合缺失收益{_missing}格按0披露')
        clean = returns_df.fillna(0.0)
        out = pd.Series(0.0, index=returns_df.index)
        for _key, period in clean.groupby(pd.Grouper(freq=freq)):
            if len(period) == 0:
                continue
            holdings = (1.0 + period).cumprod() * w
            cash = max(0.0, 1.0 - float(w.sum()))  # uninvested cash earns 0, not levered
            value = holdings.sum(axis=1) + cash
            prev = value.shift(1)
            prev.iloc[0] = 1.0
            out.loc[period.index] = (value / prev - 1.0).values
        return out

    def _monthly_rebalance(self, returns_df: pd.DataFrame, weights: Dict[str, float]) -> pd.Series:
        """每月再平衡 (weights drift within the month)"""
        return self._period_rebalance(returns_df, weights, 'ME')

    def _quarterly_rebalance(self, returns_df: pd.DataFrame, weights: Dict[str, float]) -> pd.Series:
        """每季度再平衡 (weights drift within the quarter)"""
        return self._period_rebalance(returns_df, weights, 'QE')

    def _buy_and_hold(self, returns_df: pd.DataFrame, weights: Dict[str, float]) -> pd.Series:
        """买入持有策略"""
        initial_weights = pd.Series(weights, dtype=float).reindex(returns_df.columns).fillna(0.0)
        if not np.isfinite(initial_weights.values).all(): raise ValueError('组合权重非有限拒绝')
        _missing = int(returns_df.isna().sum().sum())
        if _missing: self.last_portfolio_missing_bars = _missing; self.logger.warning(f'组合缺失收益{_missing}格按0披露')
        cumulative_returns = (1 + returns_df.fillna(0.0)).cumprod()

        # 计算每日的实际权重
        portfolio_values = cumulative_returns * initial_weights
        cash = max(0.0, 1.0 - float(initial_weights.sum()))
        total_value = portfolio_values.sum(axis=1) + cash
        portfolio_returns = total_value.pct_change()
        if len(total_value):
            portfolio_returns.iloc[0] = total_value.iloc[0] - 1.0
        portfolio_returns = portfolio_returns.fillna(0)

        return portfolio_returns

    def _calculate_portfolio_metrics(self, portfolio_returns: pd.Series) -> Dict[str, float]:
        """计算组合风险指标"""
        try:
            if len(portfolio_returns) == 0:
                return {'assessed': False, 'metrics_error': 'empty_returns'}

            # 基础指标
            _vals = portfolio_returns.values
            total_return = _rm.total_return(_vals)
            annualized_return = _rm.annualized_return(_vals)
            volatility = _rm.volatility(_vals)
            risk_free_rate = 0.02
            sharpe_ratio = _rm.sharpe_ratio(_vals, risk_free_rate)
            max_drawdown = _rm.max_drawdown(_vals)

            _m = {
                'total_return': total_return,
                'annualized_return': annualized_return,
                'volatility': volatility,
                'sharpe_ratio': sharpe_ratio,
                'max_drawdown': max_drawdown,
                'calmar_ratio': _rm.calmar_ratio(_vals)
            }
            return {k: (float(v) if v is not None and np.isfinite(v) else None)
                    for k, v in _m.items()} | {'assessed': len(_vals) >= 2}

        except Exception as e:
            self.logger.error(f"计算组合指标失败: {e}")
            return {'metrics_error': str(e)}

# 便利函数


def create_portfolio_backtest_engine(level: str = "professional") -> PortfolioBacktestEngine:
    """创建组合回测引擎"""
    level_map = {
        "basic": BacktestLevel.BASIC,
        "professional": BacktestLevel.PROFESSIONAL,
        "institutional": BacktestLevel.INSTITUTIONAL,
        "investment_bank": BacktestLevel.INVESTMENT_BANK
    }

    backtest_level = level_map.get(str(level).lower())
    if backtest_level is None: raise ValueError(f'未知backtest level: {level!r}')
    return PortfolioBacktestEngine(backtest_level=backtest_level)


if __name__ == "__main__":
    logger.info("统一回测引擎 - FactorWeave-Quant 系统")
    logger.info("=" * 50)
    logger.info("功能特性:")
    logger.info("修复了15个关键bug")
    logger.info("专业级风险指标计算")
    logger.info("完整的向后兼容性")
    logger.info("对标专业量化软件")
    logger.info("=" * 50)
