
# 安全工具函数 - 自动生成
import hashlib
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


@dataclass
class UnifiedRiskMetrics:
    """统一风险指标数据类"""
    # 基础收益指标
    total_return: float = 0.0
    annualized_return: float = 0.0
    volatility: float = 0.0

    # 风险调整收益指标
    sharpe_ratio: float = 0.0
    sortino_ratio: float = 0.0
    calmar_ratio: float = 0.0
    omega_ratio: float = 0.0

    # 风险指标
    max_drawdown: float = 0.0
    max_drawdown_duration: int = 0
    var_95: float = 0.0
    var_99: float = 0.0
    cvar_95: float = 0.0
    cvar_99: float = 0.0

    # 高阶矩
    skewness: float = 0.0
    kurtosis: float = 0.0

    # 相对指标
    beta: float = 0.0
    alpha: float = 0.0
    tracking_error: float = 0.0
    information_ratio: float = 0.0
    treynor_ratio: float = 0.0

    # 下行风险指标
    downside_deviation: float = 0.0
    upside_capture: float = 0.0
    downside_capture: float = 0.0

    # 尾部风险指标
    tail_ratio: float = 0.0
    common_sense_ratio: float = 0.0

    # 交易统计
    win_rate: float = 0.0
    profit_factor: float = 0.0
    recovery_factor: float = 0.0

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
                 use_vectorized_engine: bool = True,
                 auto_select_engine: bool = True,
                 execution_model: str = 'fixed'):
        """
        初始化统一回测引擎

        Args:
            backtest_level: 回测级别
            risk_management_level: 风险管理级别
            use_vectorized_engine: 是否使用向量化引擎（提升3-5倍性能）
            auto_select_engine: 是否自动选择最优引擎
            execution_model: 成交模型 ('fixed', 'vwap', 'random')
        """
        self.backtest_level = backtest_level
        self.risk_management_level = risk_management_level
        self.use_vectorized_engine = use_vectorized_engine
        self.auto_select_engine = auto_select_engine
        self._execution_model = execution_model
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

        # 初始化风险管理器
        self.risk_manager = None
        try:
            self.risk_manager = RiskManager()
            self.risk_manager.initialize()
            self.logger.info("风险管理器初始化成功")
        except Exception as e:
            self.logger.warning(f"风险管理器初始化失败，将跳过风险检查: {e}")
            self.risk_manager = None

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
        try:
            from backtest.backtest_validator import ProfessionalBacktestValidator, BacktestValidationLevel
            validation_level = BacktestValidationLevel.PROFESSIONAL
            self.data_validator = ProfessionalBacktestValidator(validation_level)
            self.logger.info("数据验证器初始化成功")
        except ImportError as e:
            self.logger.warning(f"数据验证器导入失败: {e}")
        except Exception as e:
            self.logger.error(f"数据验证器初始化失败: {e}")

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
        else:  # INVESTMENT_BANK
            self.precision_level = 10
            self.risk_metrics_count = 25
            self.enable_parallel = True

    def run_backtest(self,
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
                     cost_model=None) -> Dict[str, Any]:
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
            execution_model: 成交模型 ('fixed', 'vwap', 'random')
            progress_callback: 进度回调函数，签名：callback(bar_index, total_bars, current_result)
            mode_context: 交易模式上下文（可选）

        Returns:
            包含回测结果的 Dict
        """
        # One CostModel for both paths (previously the vectorized path never
        # received stamp tax / min commission, so its stamp tax was 0).
        # Q12: position_size is a fraction of capital, not leverage.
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
        if execution_model not in ('fixed', 'vwap', 'random'):
            raise ValueError(
                f"execution_model must be fixed/vwap/random: "
                f"{execution_model!r}")
        for _n,_v in (('stop_loss_pct',stop_loss_pct),('take_profit_pct',take_profit_pct)):
            if _v is not None and (isinstance(_v,bool) or not _math.isfinite(float(_v)) or float(_v)<=0):
                raise ValueError(f"{_n} must be >0 or None: {_v!r}")
        if max_holding_periods is not None and (isinstance(max_holding_periods,bool) or int(max_holding_periods)!=max_holding_periods or max_holding_periods<=0):
            raise ValueError(f"max_holding_periods must be positive int or None: {max_holding_periods!r}")
        cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
            slippage_pct=slippage_pct, min_commission=min_commission,
            stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
            allow_short=allow_short)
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
            except Exception:
                pass
        self.cost_model = cm
        # R3: adjusted prices distort lot/min-commission/notional; label it.
        self._adj_warning = None
        self._backtest_warnings = [
            "成交时点: 信号于t日收盘形成、t+1日收盘成交; 止损/止盈仅按收盘价判定"]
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
        except Exception:
            pass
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
                if mode_context.mode.is_live:
                    self.logger.info("实盘模式：使用实时数据，性能敏感")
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

            # 检查是否为空数据处理结果
            if processed_data.empty:
                self.logger.info("空数据处理完成")
                # 【新增】空数据时也要通知完成
                if progress_callback and callable(progress_callback):
                    try:
                        progress_callback(0, total_bars, {"status": "empty_data"})
                    except Exception as e:
                        self.logger.debug(f"空数据进度回调失败：{e}")
                return processed_data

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
                'equity_curve': equity_curve,
                'trades': self.trades,
                'total_trades': len(self.trades),
                'final_equity': equity_curve.iloc[-1] if equity_curve is not None and len(equity_curve) > 0 else initial_capital,
                'win_rate': self.metrics.win_rate if self.metrics is not None else 0,
                'max_drawdown': self.metrics.max_drawdown if self.metrics is not None else 0,
                'profit_factor': self.metrics.profit_factor if self.metrics is not None else 0,
                'cost_model': cm.to_dict(),
                'warnings': list(getattr(self, '_backtest_warnings', [])),
                'adjustment_warning': getattr(self, '_adj_warning', None),
                'execution_timing': 'signal_t_close_execute_t_plus_1_close',
            }
            
            # 添加风险指标到结果中
            if self.metrics is not None:
                # 将dataclass转换为字典
                from dataclasses import asdict
                metrics_dict = asdict(self.metrics)
                result_dict.update(metrics_dict)
            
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

        # 使用专业数据验证器（如果可用）
        if self.data_validator:
            try:
                # 验证输入数据
                validation_result = self.data_validator.validate_backtest_data(
                    processed_data, signal_col, price_col
                )
                if hasattr(validation_result, 'is_valid'):
                    if not validation_result.is_valid:
                        self.logger.warning(f"数据验证发现问题: {validation_result.errors}")
                        # 可以选择继续或抛出异常
                        if hasattr(validation_result, 'severity') and validation_result.severity == 'critical':
                            raise ValueError(f"数据验证失败: {validation_result.errors}")
                    else:
                        self.logger.info("数据验证通过")
                else:
                    self.logger.info("数据验证完成")
            except Exception as e:
                self.logger.warning(f"数据验证器执行失败: {e}")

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
                trade_mask = position_changes.abs() > 0.001
                if trade_mask.any():
                    trade_indices = np.where(trade_mask)[0]
                    open_trades = []
                    for i in trade_indices:
                        change = position_changes.iloc[i]
                        raw_price = results.iloc[i][price_col] if price_col in results.columns else 0
                        price = cm.execution_price(float(raw_price), is_buy=change > 0) if raw_price else 0
                        current_date = results.index[i] if hasattr(results.index, '__getitem__') else i
                        is_sell_txn = change < 0
                        fees = cm.fees(abs(change) * price, is_sell=is_sell_txn)
                        closing = open_trades and (
                            (open_trades[0]['direction'] > 0 and is_sell_txn) or
                            (open_trades[0]['direction'] < 0 and not is_sell_txn))
                        if closing:
                            entry = open_trades.pop(0)
                            shares = entry['shares']
                            direction = entry['direction']
                            gross = (price - entry['entry_price']) * shares * direction
                            total_fees = entry['fees_total'] + fees.total
                            self.trades.append({
                                'entry_date': entry['entry_date'],
                                'entry_price': entry['entry_price'],
                                'exit_date': current_date,
                                'exit_price': price,
                                'shares': shares,
                                'direction': direction,
                                'commission': entry['commission'] + fees.commission,
                                'stamp_tax': entry['stamp_tax'] + fees.stamp_tax,
                                'transfer_fee': entry['transfer_fee'] + fees.transfer_fee,
                                'trade_profit': gross - total_fees,
                            })
                        else:
                            open_trades.append({
                                'entry_date': current_date,
                                'entry_price': price,
                                'shares': abs(change),
                                'direction': 1 if change > 0 else -1,
                                'commission': fees.commission,
                                'stamp_tax': fees.stamp_tax,
                                'transfer_fee': fees.transfer_fee,
                                'fees_total': fees.total,
                            })

            # 向量化计算持仓每日盈亏（做多+做空）
            if 'position' in results.columns and price_col in results.columns:
                EPSILON = 1e-10
                close_prices = results[price_col].values.astype(float)
                self.positions = results['position'].values.astype(float)
                if 'entry_price' in results.columns:
                    self.entry_prices = results['entry_price'].values.astype(float)
                else:
                    self.entry_prices = np.full(len(results), close_prices[0], dtype=float)
                self.cumulative_pnl = np.zeros(len(results), dtype=float)

                long_mask = self.positions > 0
                if long_mask.any():
                    long_entry_prices = self.entry_prices[long_mask]
                    long_exit_prices = close_prices[long_mask]
                    safe_long_entry = np.where(np.abs(long_entry_prices) < EPSILON, EPSILON, long_entry_prices)
                    long_pnl = (long_exit_prices - safe_long_entry) * np.abs(self.positions[long_mask])
                    self.cumulative_pnl[long_mask] += long_pnl

                short_mask = self.positions < 0
                if short_mask.any():
                    short_entry_prices = self.entry_prices[short_mask]
                    short_exit_prices = close_prices[short_mask]
                    safe_short_entry = np.where(np.abs(short_entry_prices) < EPSILON, EPSILON, short_entry_prices)
                    short_pnl = (safe_short_entry - short_exit_prices) * np.abs(self.positions[short_mask])
                    self.cumulative_pnl[short_mask] += short_pnl

                results['cumulative_pnl'] = self.cumulative_pnl

            self.logger.info(f"向量化回测完成，交易次数: {len(self.trades)}")
            return results

        except Exception as e:
            self.logger.error(f"向量化回测失败: {e}")
            # 降级到标准引擎
            self.logger.info("降级使用标准引擎")
            self.logger.warning("向量化降级标准引擎，保留止损/止盈/持有期参数")
            return self._run_core_backtest(
                data, signal_col, price_col, initial_capital,
                position_size, cm.commission_pct, cm.slippage_pct,
                cm.min_commission, stop_loss_pct, take_profit_pct,
                max_holding_periods, True, cost_model=cm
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
                    # 尝试将索引转换为日期类型
                    try:
                        data.index = pd.to_datetime(data.index)
                    except Exception:
                        raise ValueError("数据必须有日期索引或datetime/date列")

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
            # 空数据返回空的DataFrame，包含必要的列结构
            self.logger.warning("输入数据为空，返回空结果")
            empty_result = pd.DataFrame(columns=['capital', 'position', 'returns'])
            return empty_result

        # 检查必要列
        required_columns = ['open', 'high', 'low', 'close', 'volume']
        missing_columns = [col for col in required_columns if col not in data.columns]

        if missing_columns:
            self.logger.warning(f"数据缺少列: {missing_columns}")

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

        # 检查缺失值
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
        except ImportError:
            # 如果导入失败，返回原数据
            self.logger.warning("无法导入统一的数据预处理模块，使用原数据")
            return df
        except Exception as e:
            self.logger.error(f"数据预处理失败: {str(e)}")
            return df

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

            # 风险管理检查（StopLoss / PositionSizing）
            if has_risk_manager and current_signal != 0 and trade_state['position'] == 0:
                t_risk_start = time.perf_counter()
                # R3: amount=equity*position_size vs default single cap 0.1
                # silently blocked every buy when position_size>0.1.
                # Cap requested amount at the risk limit instead of rejecting.
                _cap = getattr(self.risk_manager, 'max_single_position', 1.0)
                _amt = trade_state['current_equity'] * min(position_size, _cap)
                risk_ok = self.risk_manager.check_trade(current_signal, current_price, trade_state['current_equity'], amount=_amt)
                t_risk_total += time.perf_counter() - t_risk_start
                risk_check_count += 1
                if not risk_ok:
                    risk_block_count += 1
                    if trade_state['position'] != 0:
                        trade_state['holding_periods'] += 1
                    self._update_account_status_numpy(capital_array, equity_array, i, trade_state, current_price)
                    position_array[i] = trade_state['position']
                    continue

            # 更新持有期（交易日）
            if trade_state['position'] != 0:
                trade_state['holding_periods'] += 1

            # 检查止损止盈和最大持有期
            exit_triggered, exit_reason = self._check_exit_conditions(
                trade_state, current_price, stop_loss_pct, take_profit_pct, max_holding_periods
            )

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
            if has_risk_manager:
                # sync real holdings/peak so risk checks are not self-certifying
                self.risk_manager.current_equity = trade_state['current_equity']
                self.risk_manager.peak_equity = max(getattr(self.risk_manager,'peak_equity',0) or 0, trade_state['current_equity'])
                if trade_state['position'] != 0:
                    self.risk_manager.current_positions['backtest'] = {'amount': abs(trade_state['position']*current_price)}
                else:
                    self.risk_manager.current_positions.pop('backtest', None)

        # 将结果写回DataFrame（向量化批量赋值）
        results.iloc[:, capital_col_idx] = capital_array
        results.iloc[:, equity_col_idx] = equity_array
        results['position'] = position_array

        t_loop = time.perf_counter() - t_loop_start
        self.logger.info(f"[回测循环] 完成 | 总耗时={t_loop:.4f}s | 步数={n_rows} | 平均每步={t_loop/n_rows*1000:.3f}ms")
        if risk_check_count > 0:
            self.logger.info(f"[风险管理] 检查次数={risk_check_count} | 阻止交易={risk_block_count} | 总耗时={t_risk_total:.4f}s | 平均={t_risk_total/risk_check_count*1000:.3f}ms")

        # 向量化计算收益率（替换循环内逐笔计算，性能提升约15-25%）
        results['returns'] = results['equity'].pct_change().fillna(0.0)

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
            'shares': 0,
            'entry_value': 0.0
        }

    def _check_exit_conditions(self, trade_state: Dict[str, Any], current_price: float,
                               stop_loss_pct: Optional[float], take_profit_pct: Optional[float],
                               max_holding_periods: Optional[int]) -> Tuple[bool, str]:
        """检查退出条件"""
        if trade_state['position'] == 0:
            return False, ''

        # 止损检查
        if stop_loss_pct is not None:
            if (trade_state['position'] > 0 and
                    current_price <= trade_state['entry_price'] * (1 - stop_loss_pct)):
                return True, 'Stop Loss'
            elif (trade_state['position'] < 0 and
                  current_price >= trade_state['entry_price'] * (1 + stop_loss_pct)):
                return True, 'Stop Loss'

        # 止盈检查
        if take_profit_pct is not None:
            if (trade_state['position'] > 0 and
                    current_price >= trade_state['entry_price'] * (1 + take_profit_pct)):
                return True, 'Take Profit'
            elif (trade_state['position'] < 0 and
                  current_price <= trade_state['entry_price'] * (1 - take_profit_pct)):
                return True, 'Take Profit'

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

        if execution_model == 'vwap':
            px = self._calculate_vwap_price(results, i, base_price, is_buy, slippage_pct)
        elif execution_model == 'random':
            px = self._calculate_random_price(results, i, base_price, is_buy, slippage_pct)
        elif is_buy:
            px = base_price * (1 + slippage_pct)
        else:
            px = base_price * (1 - slippage_pct)
        # Q10: a fill cannot print outside TODAY's traded range. The
        # vwap/random models are seeded from yesterday's high/low and
        # could fill above today's high / below today's low.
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

    def _calculate_vwap_price(self, results: pd.DataFrame, i: int,
                              base_price: float, is_buy: bool,
                              slippage_pct: float = None) -> float:
        """
        计算VWAP成交价格（成交量加权平均价格）
        
        基于前一日高低价和成交量模拟真实市场成交（避免look-ahead bias）

        Args:
            results: 回测结果DataFrame
            i: 当前索引
            base_price: 基准价格
            is_buy: 是否买入
            slippage_pct: 滑点比例
            
        Returns:
            float: VWAP成交价格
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
            
            typical_price = (high + low + base_price) / 3.0
            
            volume_factor = min(volume / 10000000.0, 1.0)
            vwap_price = typical_price * (1 - 0.001 * volume_factor)
            
            seed = self._deterministic_seed(i, results.index[i])
            intraday_variation = random.Random(seed).uniform(-0.002, 0.002)
            vwap_price *= (1 + intraday_variation)
            
            if is_buy:
                vwap_price *= (1 + slippage_pct * 0.5)
            else:
                vwap_price *= (1 - slippage_pct * 0.5)
            
            self.logger.debug(f"VWAP成交价: 基准价={base_price:.2f}, VWAP={vwap_price:.2f}, "
                            f"最高={high:.2f}, 最低={low:.2f}")
            
            return vwap_price
            
        except Exception as e:
            self.logger.warning(f"VWAP计算失败，使用固定价格: {e}")
            if is_buy:
                return base_price * (1 + slippage_pct)
            else:
                return base_price * (1 - slippage_pct)
    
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

    def _process_trading_signals(self, results: pd.DataFrame, i: int,
                                 trade_state: Dict[str, Any], signal: float,
                                 price: float, exit_triggered: bool, exit_reason: str,
                                 enable_compound: bool, commission_pct: float = None,
                                 slippage_pct: float = None, min_commission: float = None,
                                 position_size: float = 1.0, stamp_tax_pct: float = None,
                                 transfer_fee_pct: float = None,
                                 allow_short: bool = None, cost_model=None):
        """处理交易信号. Costs from one CostModel; A-share short opening is
        rejected unless allow_short (closing is never gated)."""
        cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
            slippage_pct=slippage_pct, min_commission=min_commission,
            stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
            allow_short=allow_short)
        # Q9: standard engine had NO limit-up/down or suspension gate
        # (the vectorized core had one): it happily bought sealed
        # limit-ups and sold sealed limit-downs. Gate fills with the
        # single-source core.quant_rules.tradeability. A blocked close
        # is deferred to a later bar (market cannot fill it), which is
        # distinct from a risk rule blocking an exit.
        # R5: pending 携带(与向量核一致):被涨跌停/停牌/T+1挡住的一次性
        # 信号不消失,下一根无新信号时重试;新非零信号覆盖;成交清除。
        _pending = trade_state.get('pending_signal', 0.0) or 0.0
        if signal == 0 and _pending != 0 and not exit_triggered:
            signal = _pending
        elif signal != 0:
            # R6: a fresh nonzero signal supersedes any blocked pending
            # intent (previously the stale buy executed bars later).
            trade_state['pending_signal'] = 0.0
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
                self._execute_close_position(
                    results, i, trade_state, price, exit_reason or 'Signal',
                    cost_model=cm)
                exited_this_bar = True
                trade_state['pending_signal'] = 0.0
            else:
                trade_state['pending_signal'] = -trade_state['position']
                self.logger.debug(
                    f"平仓被市场规则顺延({_tb.reason}): bar={i}")
        _can_open = _tb.can_buy if signal > 0 else _tb.can_sell
        if (not exited_this_bar and trade_state['position'] == 0
                and signal != 0 and cm.can_open(signal, 0)):
            if _can_open:
                self._execute_open_position(
                    results, i, trade_state, signal, price, enable_compound,
                    position_size=position_size, cost_model=cm)
                if trade_state['position'] != 0:
                    trade_state['pending_signal'] = 0.0
            else:
                trade_state['pending_signal'] = signal  # R5: 涨停买/跌停卖顺延
        # T+1: 当日买入当日卖出信号顺延到下一交易日
        if (trade_state['position'] != 0 and _same_day
                and signal == -trade_state['position']):
            trade_state['pending_signal'] = signal

    def _execute_open_position(self, results: pd.DataFrame, i: int,
                               trade_state: Dict[str, Any], signal: float,
                               price: float, enable_compound: bool,
                               commission_pct: float = None, slippage_pct: float = None,
                               min_commission: float = None, position_size: float = 0.9,
                               stamp_tax_pct: float = None,
                               transfer_fee_pct: float = None,
                               allow_short: bool = None, cost_model=None):
        """执行开仓 (long by default; short only if CostModel.allow_short)."""
        cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
            slippage_pct=slippage_pct, min_commission=min_commission,
            stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
            allow_short=allow_short)
        if not cm.can_open(signal, trade_state['position']):
            return  # A-share: short opening rejected, stay flat
        current_date = results.index[i]
        t_exec = time.perf_counter()
        direction = "LONG" if signal > 0 else "SHORT"
        is_buy = signal > 0
        actual_price = self._calculate_execution_price(
            results, i, price, is_buy, cm.slippage_pct)
        # Q11: non-compounding sizes off INITIAL capital (capped by
        # cash on hand after losses); current_capital already includes
        # realised profits, so the old switch changed nothing.
        _base = (trade_state['current_equity'] if enable_compound else
                 min(trade_state.get('initial_capital',
                                     trade_state['current_capital']),
                     trade_state['current_capital']))
        available_capital = _base * position_size
        if actual_price <= 0 or available_capital <= 0:
            shares = 0
        elif is_buy:
            # exact incl. min commission/transfer at the actual fill price
            # (vwap/random models differ from fixed slippage); int shares
            shares = int(available_capital / (actual_price * (
                1.0 + cm.commission_pct + cm.transfer_fee_pct)))
            if shares * actual_price * cm.commission_pct < cm.min_commission:
                shares = int((available_capital - cm.min_commission) / (
                    actual_price * (1.0 + cm.transfer_fee_pct))) \
                    if available_capital > cm.min_commission else 0
        else:
            # R3: short sizing incl. fees (align JIT), was budget/price overdraw.
            shares = int(available_capital / (actual_price * (
                1.0 + cm.commission_pct + cm.stamp_tax_pct + cm.transfer_fee_pct)))
            if shares * actual_price * cm.commission_pct < cm.min_commission:
                shares = int((available_capital - cm.min_commission) / (
                    actual_price * (1.0 + cm.stamp_tax_pct + cm.transfer_fee_pct))) \
                    if available_capital > cm.min_commission else 0
        shares = int(cm.round_down_lot(shares))  # A-share whole-lot opening
        if shares > 0:
            trade_value = shares * actual_price
            fees = cm.fees(trade_value, is_sell=not is_buy)
            trade_state['position'] = 1 if is_buy else -1
            trade_state['entry_price'] = actual_price
            trade_state['entry_date'] = current_date
            trade_state['shares'] = shares
            trade_state['entry_value'] = trade_value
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
            self.trades.append({
                'entry_date': current_date,
                'entry_price': actual_price,
                'position': trade_state['position'],
                'shares': shares,
                'commission': fees.commission,
                'stamp_tax': fees.stamp_tax,
                'transfer_fee': fees.transfer_fee,
                'entry_value': trade_value,
            })
            t_elapsed = time.perf_counter() - t_exec
            if t_elapsed > 0.001:
                self.logger.debug(f"[交易执行] OPEN {direction} | price={actual_price:.4f} | shares={shares} | commission={fees.commission:.2f} | stamp={fees.stamp_tax:.2f} | 耗时={t_elapsed*1000:.2f}ms")

    def _execute_close_position(self, results: pd.DataFrame, i: int,
                                trade_state: Dict[str, Any], price: float, exit_reason: str,
                                commission_pct: float = None, slippage_pct: float = None,
                                min_commission: float = None, stamp_tax_pct: float = None,
                                transfer_fee_pct: float = None,
                                allow_short: bool = None, cost_model=None):
        """执行平仓. Sell-close pays stamp tax; cover (buy) does not."""
        if trade_state['position'] == 0:
            return
        cm = resolve_cost_model(cost_model, commission_pct=commission_pct,
            slippage_pct=slippage_pct, min_commission=min_commission,
            stamp_tax_pct=stamp_tax_pct, transfer_fee_pct=transfer_fee_pct,
            allow_short=allow_short)
        current_date = results.index[i]
        is_sell = trade_state['position'] > 0
        actual_price = self._calculate_execution_price(
            results, i, price, not is_sell, cm.slippage_pct)
        trade_value = trade_state['shares'] * actual_price
        fees = cm.fees(trade_value, is_sell=is_sell)
        if trade_state['position'] > 0:
            trade_profit = trade_state['shares'] * (actual_price - trade_state['entry_price'])
        else:
            trade_profit = trade_state['shares'] * (trade_state['entry_price'] - actual_price)
        _entry_fees = 0.0
        if self.trades:
            _t = self.trades[-1]
            _entry_fees = (_t.get('commission', 0.0) + _t.get('stamp_tax', 0.0)
                           + _t.get('transfer_fee', 0.0))
        net_profit = trade_profit - fees.total - _entry_fees
        if is_sell:
            trade_state['current_capital'] += trade_value - fees.total
        else:
            trade_state['current_capital'] -= trade_value + fees.total
        results.loc[results.index[i], 'exit_price'] = float(actual_price)
        results.loc[results.index[i], 'exit_date'] = current_date
        results.loc[results.index[i], 'exit_reason'] = exit_reason
        results.loc[results.index[i], 'trade_profit'] = float(net_profit)
        results.loc[results.index[i], 'commission'] += float(fees.commission)
        if 'stamp_tax' in results.columns:
            results.loc[results.index[i], 'stamp_tax'] += float(fees.stamp_tax)
        if 'transfer_fee' in results.columns:
            results.loc[results.index[i], 'transfer_fee'] += float(fees.transfer_fee)
        results.loc[results.index[i], 'holding_periods'] = int(trade_state['holding_periods'])
        if self.trades:
            self.trades[-1].update({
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
        trade_state['entry_value'] = 0.0
        trade_state['holding_periods'] = 0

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
                return self._empty_risk_metrics()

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

            returns = results['returns'].dropna()
            if len(returns) == 0:
                return self._empty_risk_metrics()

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
                downside_deviation = 0.0
                sortino_ratio = 0.0

            drawdown = pd.Series(0.0, index=returns.index); max_drawdown = 0.0
            try:
                # Peak seeded with starting equity: first-bar loss counts.
                drawdown = pd.Series(
                    _rm.drawdown_series(returns.values), index=returns.index)
                max_drawdown = _rm.max_drawdown(returns.values)

                self.logger.debug(f"最大回撤计算完成: {max_drawdown:.6f}")
            except Exception as e:
                self.logger.error(f"最大回撤计算失败: {e}")
                max_drawdown = 0.0
            max_drawdown_duration = self._calculate_max_drawdown_duration(
                drawdown)

            # Calmar比率
            calmar_ratio = _rm.calmar_ratio(returns.values)

            var_95=cvar_95=var_99=cvar_99=0.0
            try:
                # Signed VaR: -percentile (all-gain sample => negative,
                # never abs() into a fabricated loss).
                var_95, cvar_95 = _rm.var_cvar(returns.values, 0.95)
                var_99, cvar_99 = _rm.var_cvar(returns.values, 0.99)

                self.logger.debug(f"VaR计算完成 - VaR95: {var_95:.6f}, VaR99: {var_99:.6f}")
            except Exception as e:
                self.logger.error(f"VaR计算失败: {e}")


            # 高阶矩
            skewness = stats.skew(returns) if len(returns) > 2 else 0
            kurtosis = stats.kurtosis(returns) if len(returns) > 2 else 0

            # Omega比率
            omega_ratio = self._calculate_omega_ratio(returns, 0)

            # 尾部风险指标
            tail_ratio = self._calculate_tail_ratio(returns)
            common_sense_ratio = self._calculate_common_sense_ratio(
                returns, tail_ratio)

            # 交易统计
            trade_stats = self._calculate_trade_statistics()

            # 相对指标（如果有基准数据）
            beta, alpha, tracking_error, information_ratio, treynor_ratio = 0, 0, 0, 0, 0
            upside_capture, downside_capture = 0, 0

            if benchmark_data is not None:
                benchmark_returns = self._extract_benchmark_returns(
                    benchmark_data, results.index)
                if benchmark_returns is not None:
                    (beta, alpha, tracking_error, information_ratio, treynor_ratio,
                     upside_capture, downside_capture) = self._calculate_relative_metrics(
                        returns, benchmark_returns, risk_free_rate
                    )

            t_metrics = time.perf_counter() - t_metrics_start
            self.logger.info(f"[风险指标] 完成 | 耗时={t_metrics:.4f}s | trades={len(self.trades)} | win_rate={trade_stats.get('win_rate',0):.4f} | final_equity={equity_values.iloc[-1]:.2f}")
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
                win_rate=trade_stats.get('win_rate', 0),
                profit_factor=trade_stats.get('profit_factor', 0),
                recovery_factor=trade_stats.get('recovery_factor', 0)
            )

        except Exception as e:
            self.logger.error(f"计算风险指标失败: {e}")
            return self._empty_risk_metrics()

    def _calculate_max_drawdown_duration(self, drawdown: pd.Series) -> int:
        """计算最大回撤持续期（向量化版本）"""
        try:
            is_dd = drawdown < 0
            if not is_dd.any():
                return 0
            groups = (~is_dd).cumsum()
            durations = is_dd.groupby(groups).sum()
            return int(durations.max())
        except (ValueError, TypeError, ZeroDivisionError) as e:
            logger.error(f'_calculate_max_drawdown_duration执行失败: {e}')
            return 0

    def _calculate_omega_ratio(self, returns: pd.Series, threshold: float) -> float:
        """计算Omega比率"""
        try:
            excess_returns = returns - threshold
            positive_returns = excess_returns[excess_returns > 0].sum()
            negative_returns = abs(excess_returns[excess_returns < 0].sum())

            return positive_returns / negative_returns if negative_returns != 0 else 0
        except (ValueError, TypeError, ZeroDivisionError) as e:
            logger.error(f'_calculate_omega_ratio执行失败: {e}')
            return 0

    def _calculate_tail_ratio(self, returns: pd.Series) -> float:
        """计算尾部比率"""
        try:
            returns_array = np.array(returns, dtype=np.float64)
            top_5_pct = float(np.percentile(returns_array, 95))
            bottom_5_pct = float(np.percentile(returns_array, 5))

            return abs(top_5_pct / bottom_5_pct) if bottom_5_pct != 0 else 0
        except (ValueError, TypeError, ZeroDivisionError) as e:
            logger.error(f'_calculate_tail_ratio执行失败: {e}')
            return 0

    def _calculate_common_sense_ratio(self, returns: pd.Series, tail_ratio: float) -> float:
        """计算常识比率"""
        try:
            return tail_ratio * (1 + returns.mean()) if tail_ratio != 0 else 0
        except (ValueError, TypeError, ZeroDivisionError) as e:
            logger.error(f'_calculate_common_sense_ratio执行失败: {e}')
            return 0

    def _extract_benchmark_returns(self, benchmark_data: pd.DataFrame,
                                   target_index: pd.Index) -> Optional[pd.Series]:
        """提取基准收益率"""
        try:
            _bd = benchmark_data[~benchmark_data.index.duplicated(keep='last')].sort_index()
            if 'close' in _bd.columns:
                benchmark_returns = _bd['close'].pct_change().dropna()
            elif 'returns' in benchmark_data.columns:
                benchmark_returns = _bd['returns'].dropna()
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
            if len(common_dates) < 2:
                return 0, 0, 0, 0, 0, 0, 0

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
                beta = 0.0
                alpha = 0.0
            alpha = alpha * 252  # 年化

            # 跟踪误差 - 添加类型安全处理
            try:
                tracking_diff = (aligned_returns - aligned_benchmark).astype('float64')
                tracking_error = float(tracking_diff.std()) * np.sqrt(252)

                # 信息比率
                excess_return = float(aligned_returns.mean()) - float(aligned_benchmark.mean())
                information_ratio = safe_divide(excess_return * 252, tracking_error, 0.0)

                self.logger.debug(f"跟踪误差和信息比率计算完成 - 跟踪误差: {tracking_error:.6f}, 信息比率: {information_ratio:.6f}")
            except Exception as e:
                self.logger.error(f"跟踪误差计算失败: {e}")
                tracking_error = 0.0
                information_ratio = 0.0

            # Treynor比率
            treynor_ratio = safe_divide(aligned_returns.mean() * 252 - risk_free_rate, beta, 0.0)

            # 上行/下行捕获率
            up_market = aligned_benchmark > 0
            down_market = aligned_benchmark < 0

            upside_capture = 0
            downside_capture = 0

            if up_market.sum() > 0:
                upside_capture = safe_divide(
                    aligned_returns[up_market].mean(),
                    aligned_benchmark[up_market].mean(),
                    0.0
                )

            if down_market.sum() > 0:
                downside_capture = safe_divide(
                    aligned_returns[down_market].mean(),
                    aligned_benchmark[down_market].mean(),
                    0.0
                )

            return beta, alpha, tracking_error, information_ratio, treynor_ratio, upside_capture, downside_capture

        except Exception as e:
            self.logger.error(f"计算相对指标失败: {e}")
            return 0, 0, 0, 0, 0, 0, 0

    def _calculate_trade_statistics(self) -> Dict[str, float]:
        """计算交易统计（向量化版本）"""
        try:
            if not self.trades:
                return {'win_rate': 0, 'profit_factor': 0, 'recovery_factor': 0}

            profits = np.array([t.get('trade_profit', np.nan) for t in self.trades if 'trade_profit' in t], dtype=float)
            profits = profits[np.isfinite(profits)]  # open/NaN trades excluded

            if len(profits) == 0:
                return {'win_rate': 0, 'profit_factor': 0, 'recovery_factor': 0}

            win_mask = profits > 0
            loss_mask = profits < 0

            win_rate = safe_divide(win_mask.sum(), len(profits), 0.0)

            total_profit = profits[win_mask].sum()
            total_loss = abs(profits[loss_mask].sum())
            profit_factor = float('inf') if total_loss == 0 and total_profit > 0 else safe_divide(total_profit, total_loss, 0.0)

            if self.results is not None and 'equity' in self.results.columns and len(self.results):
                _eq=self.results['equity'].astype(float); _eq=_eq[np.isfinite(_eq)]
                total_return = ((_eq.iloc[-1] / _eq.iloc[0]) - 1) if len(_eq) and _eq.iloc[0]>0 else 0.0
                max_dd = self._calculate_max_drawdown_from_equity(
                    _eq if len(_eq) else self.results['equity'])
                recovery_factor = safe_divide(total_return, max_dd, 0.0)
            else:
                recovery_factor = 0

            return {
                'win_rate': win_rate,
                'profit_factor': profit_factor,
                'recovery_factor': recovery_factor
            }

        except Exception as e:
            self.logger.error(f"计算交易统计失败: {e}")
            return {'win_rate': 0, 'profit_factor': 0, 'recovery_factor': 0}

    def _calculate_max_drawdown_from_equity(self, equity: pd.Series) -> float:
        """从权益曲线计算最大回撤"""
        try:
            eq=equity.astype(float); eq=eq[np.isfinite(eq)]
            if eq.empty: return 0.0
            running_max = eq.cummax().replace(0,np.nan)
            drawdown = (eq - running_max) / running_max
            v=abs(drawdown.min()); return float(v) if np.isfinite(v) else 0.0
        except (ValueError, TypeError, ZeroDivisionError) as e:
            logger.error(f'_calculate_max_drawdown_from_equity执行失败: {e}')
            return 0

    def _empty_risk_metrics(self) -> UnifiedRiskMetrics:
        """返回空的风险指标"""
        return UnifiedRiskMetrics()

    def get_metrics_summary(self) -> Dict[str, Any]:
        """获取指标摘要（数值格式）"""
        if self.metrics is None:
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

    def dispose(self) -> None:
        """释放资源 (HVD-241-P0-C-3, R78 4 链标准)

        Why: 宿主1 (L248 创建 risk_manager) 无任何清理方法 → 回测任务级资源
             随引擎 GC 不保证即时释放 (R241-C 子智能体 100% 确认)
        Fix: 幂等短路 + 释放 risk_manager + 清空优化引擎引用; 失败仅 warning (R8 #7)
        TDD: tests/test_r241_p0c_dispose_chains_tools_cache.py T08
        """
        if getattr(self, '_disposed', False):
            return
        try:
            if getattr(self, 'risk_manager', None) is not None:
                if hasattr(self.risk_manager, 'dispose'):
                    self.risk_manager.dispose()
                self.risk_manager = None
            for attr in ('vectorized_engine',):
                if hasattr(self, attr):
                    setattr(self, attr, None)
            self._disposed = True
            self.logger.info("UnifiedBacktestEngine disposed")
        except Exception as e:
            self.logger.warning(f"UnifiedBacktestEngine dispose 失败: {e}")
            self._disposed = True

# 便利函数


def create_unified_backtest_engine(level: str = "professional", use_vectorized_engine: bool = True,
                                   auto_select_engine: bool = True) -> UnifiedBacktestEngine:
    """
    创建统一回测引擎

    Args:
        level: 回测级别 ("basic", "professional", "institutional", "investment_bank")
        use_vectorized_engine: 是否使用向量化引擎（默认True，提升3-5倍性能）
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

    backtest_level = level_map.get(level.lower(), BacktestLevel.PROFESSIONAL)
    return UnifiedBacktestEngine(
        backtest_level=backtest_level,
        use_vectorized_engine=use_vectorized_engine,
        auto_select_engine=auto_select_engine
    )


class PortfolioBacktestEngine:
    """组合回测引擎 - 整合到统一回测系统"""

    def __init__(self, backtest_level: BacktestLevel = BacktestLevel.PROFESSIONAL):
        self.backtest_level = backtest_level
        self.logger = logger

    def run_portfolio_backtest(self, portfolio_data: Dict[str, pd.DataFrame],
                               weights: Dict[str, float],
                               rebalance_frequency: str = 'M',
                               initial_capital: float = 1000000) -> Dict[str, Any]:
        """
        运行组合回测

        Args:
            portfolio_data: 组合股票数据字典
            weights: 股票权重字典
            rebalance_frequency: 再平衡频率 ('D', 'M', 'Q', 'BH')
            initial_capital: 初始资金

        Returns:
            包含组合回测结果的字典
        """
        # Q12: validate weights at the door -- each in [0,1], sum<=1
        # (remainder is cash; >1 is unmodelled leverage), no unknown
        # tickers silently dropped.
        import math as _math
        if not portfolio_data:
            raise ValueError("portfolio_data 为空")
        _unknown = set(weights) - set(portfolio_data)
        if _unknown:
            raise ValueError(f"weights 含 portfolio_data 外标的: {_unknown}")
        for _k, _w in weights.items():
            if not _math.isfinite(float(_w)) or not (0.0 <= float(_w) <= 1.0):
                raise ValueError(f"weight[{_k}] must be in [0,1]: {_w!r}")
        _wsum = float(sum(float(w) for w in weights.values()))
        if _wsum <= 0 or _wsum > 1.0 + 1e-9:
            raise ValueError(f"weights sum must be in (0,1]: {_wsum}")
        if rebalance_frequency not in ('D','M','Q','BH'):
            raise ValueError(f"rebalance_frequency must be D/M/Q/BH: {rebalance_frequency!r}")
        if isinstance(initial_capital,bool) or not _math.isfinite(float(initial_capital)) or float(initial_capital)<=0:
            raise ValueError(f"initial_capital must be positive finite: {initial_capital!r}")
        try:
            self.logger.info(f"开始组合回测 - 股票数: {len(portfolio_data)}")

            # 对齐所有股票的时间序列
            aligned_data = self._align_portfolio_data(portfolio_data)

            # 计算组合收益
            portfolio_returns = self._calculate_portfolio_returns(
                aligned_data, weights, rebalance_frequency)

            # 构建结果DataFrame
            result = pd.DataFrame({
                'portfolio_returns': portfolio_returns,
                'cumulative_returns': (1 + portfolio_returns).cumprod() - 1,
                'portfolio_value': initial_capital * (1 + portfolio_returns).cumprod()
            })

            # 添加个股权重信息
            for stock, weight in weights.items():
                if stock in aligned_data:
                    result[f'{stock}_weight'] = weight
                    result[f'{stock}_returns'] = aligned_data[stock]['returns']

            # 计算组合风险指标
            portfolio_metrics = self._calculate_portfolio_metrics(
                portfolio_returns)

            self.logger.info("组合回测完成")

            return {
                'portfolio_result': result,
                'portfolio_metrics': portfolio_metrics,
                'individual_data': aligned_data,
                'weights': weights
            }

        except Exception as e:
            self.logger.error(f"组合回测失败: {e}")
            raise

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
                d = d.reindex(all_dates)
                price_cols = [c for c in ('open', 'high', 'low', 'close')
                              if c in d.columns]
                if price_cols:
                    d[price_cols] = d[price_cols].ffill()
                if 'close' in d.columns:
                    # recompute on the aligned (ffilled) series so
                    # filled bars earn exactly 0, not a stale return
                    d['returns'] = d['close'].pct_change()
                elif 'returns' in d.columns:
                    d['returns'] = d['returns'].fillna(0.0)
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
        weight_series = pd.Series(weights)
        return (returns_df * weight_series).sum(axis=1)

    def _period_rebalance(self, returns_df: pd.DataFrame,
                          weights: Dict[str, float], freq: str) -> pd.Series:
        """Rebalance to target weights at each period start; weights DRIFT
        within the period (holdings grow at their own returns). The old
        implementation multiplied every bar by the target weights, which is
        daily rebalancing regardless of the stated frequency."""
        w = pd.Series(weights, dtype=float).reindex(returns_df.columns).fillna(0.0)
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
        initial_weights = pd.Series(weights)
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
                return {}

            # 基础指标
            _vals = portfolio_returns.values
            total_return = _rm.total_return(_vals)
            annualized_return = _rm.annualized_return(_vals)
            volatility = _rm.volatility(_vals)
            risk_free_rate = 0.02
            sharpe_ratio = _rm.sharpe_ratio(_vals, risk_free_rate)
            max_drawdown = _rm.max_drawdown(_vals)

            return {
                'total_return': total_return,
                'annualized_return': annualized_return,
                'volatility': volatility,
                'sharpe_ratio': sharpe_ratio,
                'max_drawdown': max_drawdown,
                'calmar_ratio': _rm.calmar_ratio(_vals)
            }

        except Exception as e:
            self.logger.error(f"计算组合指标失败: {e}")
            return {}

# 便利函数


def create_portfolio_backtest_engine(level: str = "professional") -> PortfolioBacktestEngine:
    """创建组合回测引擎"""
    level_map = {
        "basic": BacktestLevel.BASIC,
        "professional": BacktestLevel.PROFESSIONAL,
        "institutional": BacktestLevel.INSTITUTIONAL,
        "investment_bank": BacktestLevel.INVESTMENT_BANK
    }

    backtest_level = level_map.get(level.lower(), BacktestLevel.PROFESSIONAL)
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
