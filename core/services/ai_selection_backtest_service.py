"""
AI选股回测服务

基于现有UnifiedBacktestEngine，为AI选股策略提供专业的回测功能
支持个性化策略回测、多维度绩效分析和AI选股特有指标
"""

import json
import traceback
import random
import numpy as np
import pandas as pd
from typing import Dict, List, Any, Optional, Tuple, Union
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from enum import Enum
from concurrent.futures import ThreadPoolExecutor, as_completed
import sqlite3
import threading
from collections import defaultdict

# 现有的回测引擎和指标计算
from backtest.unified_backtest_engine import (
    UnifiedBacktestEngine, BacktestLevel, UnifiedRiskMetrics,
    RiskManagementLevel
)

# AI选股相关服务
from .ai_selection_integration_service import (
    AISelectionIntegrationService, StockSelectionCriteria, SelectionStrategy,
    StockSelectionResult, SelectionPerformanceMetrics,
    survivorship_bias_metadata
)

# 用户画像和个性化引擎
from ..ai.personalized_stock_selection_engine import (
    PersonalizedStockSelectionEngine, PersonalizedSelectionCriteria,
    InvestmentProfile, InvestmentExperience
)

# 数据库服务
from .database_service import DatabaseService

from loguru import logger


class BacktestReportType(Enum):
    """回测报告类型"""
    BASIC = "basic"                    # 基础报告
    PROFESSIONAL = "professional"      # 专业报告
    DETAILED = "detailed"             # 详细报告
    INSTITUTIONAL = "institutional"   # 机构级报告


class AISelectionBacktestConfig:
    """AI选股回测配置"""
    
    def __init__(self,
                 backtest_level: BacktestLevel = BacktestLevel.PROFESSIONAL,
                 initial_capital: float = 1000000.0,
                 position_size: float = 0.95,
                 commission_pct: float = 0.0003,
                 slippage_pct: float = 0.0002,
                 min_commission: float = 5.0,
                 stop_loss_pct: Optional[float] = 0.15,
                 take_profit_pct: Optional[float] = 0.30,
                 max_holding_periods: Optional[int] = 60,
                 enable_compound: bool = True,
                 rebalancing_frequency: str = 'monthly',
                 benchmark_symbol: str = '000300',  # 沪深300
                 risk_free_rate: float = 0.03,
                 confidence_level: float = 0.95,
                 enable_monte_carlo: bool = False,
                 monte_carlo_simulations: int = 1000,
                 enable_stress_test: bool = True,
                 report_type: BacktestReportType = BacktestReportType.PROFESSIONAL,
                 start_date=None, end_date=None):
        """
        初始化AI选股回测配置
        
        Args:
            backtest_level: 回测级别
            initial_capital: 初始资金
            position_size: 仓位大小
            commission_pct: 手续费比例
            slippage_pct: 滑点比例
            min_commission: 最小手续费
            stop_loss_pct: 止损比例
            take_profit_pct: 止盈比例
            max_holding_periods: 最大持有期
            enable_compound: 是否启用复利
            rebalancing_frequency: 调仓频率
            benchmark_symbol: 基准指数代码
            risk_free_rate: 无风险利率
            confidence_level: 置信水平
            enable_monte_carlo: 是否启用蒙特卡洛模拟
            monte_carlo_simulations: 蒙特卡洛模拟次数
            enable_stress_test: 是否启用压力测试
            report_type: 报告类型
        """
        from core.bool_parsing import strict_bool as _sb
        import math as _m
        for _n,_v in [('initial_capital',initial_capital),('position_size',position_size),
                      ('commission_pct',commission_pct),('slippage_pct',slippage_pct),
                      ('min_commission',min_commission),('risk_free_rate',risk_free_rate),
                      ('confidence_level',confidence_level)]:
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v):
                raise ValueError(f'{_n}须有限数值')
        if initial_capital <= 0 or not (0 < position_size <= 1) or commission_pct < 0 or slippage_pct < 0 or min_commission < 0 or not (0 < confidence_level < 1):
            raise ValueError('回测配置数值范围非法')
        for _n,_v in [('stop_loss_pct',stop_loss_pct),('take_profit_pct',take_profit_pct)]:
            if _v is not None and (isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m.isfinite(_v) or not (0 < _v <= 1)):
                raise ValueError(f'{_n}须(0,1]')
        if max_holding_periods is not None and (isinstance(max_holding_periods,bool) or not isinstance(max_holding_periods,int) or max_holding_periods <= 0):
            raise ValueError('max_holding_periods须正整数')
        if isinstance(monte_carlo_simulations,bool) or not isinstance(monte_carlo_simulations,int) or not (1 <= monte_carlo_simulations <= 10000):
            raise ValueError('monte_carlo_simulations须1..10000正整数(硬上限防无界计算)')
        from core.bool_parsing import is_valid_bool_value as _ibv_cfg
        for _n,_v in [('enable_compound',enable_compound),
                      ('enable_monte_carlo',enable_monte_carlo),
                      ('enable_stress_test',enable_stress_test)]:
            if not _ibv_cfg(_v):
                raise ValueError(f'{_n}须bool: {_v!r}')
        enable_compound=_sb(enable_compound); enable_monte_carlo=_sb(enable_monte_carlo); enable_stress_test=_sb(enable_stress_test)
        if not isinstance(backtest_level, BacktestLevel):
            raise ValueError(f'backtest_level须BacktestLevel: {backtest_level!r}')
        if not isinstance(report_type, BacktestReportType):
            raise ValueError(f'report_type须BacktestReportType: {report_type!r}')
        if not isinstance(benchmark_symbol, str) or not benchmark_symbol.strip():
            raise ValueError('benchmark_symbol须非空字符串')
        benchmark_symbol = benchmark_symbol.strip()
        if commission_pct > 0.1 or slippage_pct > 0.1 or not (-0.1 <= risk_free_rate <= 1):
            raise ValueError('commission/slippage/risk_free_rate范围非法')
        # 日期:须成对 datetime/date 且 start<=end,不一致构造期拒绝
        if (start_date is None) != (end_date is None):
            raise ValueError('start_date/end_date须成对提供')
        if start_date is not None:
            from datetime import date as _date_cfg
            def _as_date(_v):
                if isinstance(_v, datetime):
                    return _v.date()
                if isinstance(_v, _date_cfg):
                    return _v
                if isinstance(_v, str):
                    return datetime.fromisoformat(_v.strip()).date()
                raise ValueError('start_date/end_date须date/datetime/ISO字符串')
            try:
                _sd, _ed = _as_date(start_date), _as_date(end_date)
            except ValueError:
                raise ValueError('start_date/end_date须date/datetime/ISO字符串')
            if _sd > _ed:
                raise ValueError('start_date>end_date')
        self.backtest_level = backtest_level
        self.initial_capital = initial_capital
        self.position_size = position_size
        self.commission_pct = commission_pct
        self.slippage_pct = slippage_pct
        self.min_commission = min_commission
        self.stop_loss_pct = stop_loss_pct
        self.take_profit_pct = take_profit_pct
        self.max_holding_periods = max_holding_periods
        self.enable_compound = enable_compound
        if rebalancing_frequency not in ('daily', 'monthly', 'quarterly', 'none'):
            raise ValueError(
                f"rebalancing_frequency 须为 daily/monthly/quarterly/none, "
                f"收到 {rebalancing_frequency!r}")
        self.rebalancing_frequency = rebalancing_frequency
        self.benchmark_symbol = benchmark_symbol
        self.risk_free_rate = risk_free_rate
        self.confidence_level = confidence_level
        self.enable_monte_carlo = enable_monte_carlo
        self.monte_carlo_simulations = monte_carlo_simulations
        self.enable_stress_test = enable_stress_test
        self.report_type = report_type
        self.start_date = start_date
        self.end_date = end_date


@dataclass
class AISelectionBacktestResult:
    """AI选股回测结果"""
    
    # 基本回测结果
    backtest_result: pd.DataFrame
    unified_risk_metrics: UnifiedRiskMetrics
    benchmark_data: Optional[pd.DataFrame] = None
    
    # AI选股特有指标
    ai_selection_metrics: Optional[Dict[str, Any]] = None
    personalization_impact: Optional[Dict[str, Any]] = None
    selection_accuracy: Optional[Dict[str, Any]] = None
    recommendation_quality: Optional[Dict[str, Any]] = None
    
    # 详细分析结果
    monte_carlo_results: Optional[Dict[str, Any]] = None
    stress_test_results: Optional[Dict[str, Any]] = None
    factor_attribution: Optional[Dict[str, Any]] = None
    
    # 元数据
    backtest_config: AISelectionBacktestConfig = field(default_factory=AISelectionBacktestConfig)
    calculation_timestamp: datetime = field(default_factory=datetime.now)
    execution_time: float = 0.0
    total_simulations: int = 0
    # 幸存者偏差标注：历史回测股票池为硬编码存活标的时恒为 True；
    # 成分生效日未知记 None，不编造（无 PIT 历史成分数据）。
    survivorship_bias_warning: bool = True
    universe_metadata: Dict[str, Any] = field(default_factory=dict)

    def cleanup(self):
        """显式清理大型DataFrame引用，释放内存"""
        import gc
        if self.backtest_result is not None and not self.backtest_result.empty:
            del self.backtest_result
            self.backtest_result = pd.DataFrame()
        if self.benchmark_data is not None and not self.benchmark_data.empty:
            del self.benchmark_data
            self.benchmark_data = None
        gc.collect()
        logger.debug(f"AISelectionBacktestResult.cleanup: 内存已释放")


@dataclass
class AISelectionBacktestSummary:
    """AI选股回测摘要"""
    
    # 核心绩效指标
    total_return: float = 0.0
    annualized_return: float = 0.0
    volatility: float = 0.0
    sharpe_ratio: float = 0.0
    max_drawdown: float = 0.0
    calmar_ratio: float = 0.0
    
    # AI选股特有指标
    ai_selection_accuracy: float = 0.0
    personalization_benefit: float = 0.0
    recommendation_precision: float = 0.0
    factor_effectiveness: float = 0.0
    
    # 风险指标
    var_95: float = 0.0
    cvar_95: float = 0.0
    downside_deviation: float = 0.0
    tail_ratio: float = 0.0
    
    # 交易统计
    total_trades: int = 0
    win_rate: float = 0.0
    profit_factor: float = 0.0
    avg_holding_period: float = 0.0
    
    # 比较基准
    benchmark_return: float = 0.0
    excess_return: float = 0.0
    information_ratio: float = 0.0
    tracking_error: float = 0.0


class AISelectionBacktestService:
    """
    AI选股回测服务
    
    基于现有UnifiedBacktestEngine，为AI选股策略提供专业回测功能
    """
    
    def __init__(self, 
                 database_service: Optional[DatabaseService] = None,
                 ai_selection_service: Optional[AISelectionIntegrationService] = None,
                 personalization_engine: Optional[PersonalizedStockSelectionEngine] = None):
        """
        初始化AI选股回测服务
        
        Args:
            database_service: 数据库服务
            ai_selection_service: AI选股集成服务
            personalization_engine: 个性化引擎
        """
        self.database_service = database_service
        self.ai_selection_service = ai_selection_service
        self.personalization_engine = personalization_engine
        
        # 初始化统一回测引擎
        # 标准引擎: 向量化核不执行 RiskManager 风控(最大总仓/单股/
        # 回撤), 袖套回测同样不能绕过。
        self.unified_engine = UnifiedBacktestEngine(
            backtest_level=BacktestLevel.PROFESSIONAL,
            risk_management_level=RiskManagementLevel.PROFESSIONAL,
            use_vectorized_engine=False,
            auto_select_engine=True
        )
        
        # 缓存管理
        self._cache_lock = threading.Lock()
        self._tls = threading.local()  # universe_metadata按线程隔离,批量并行不串户
        self._batch_lock = threading.RLock()  # 批量状态串行化
        self._last_batch_failures = []
        self.last_batch_failures = []
        self.last_batch_status = 'never_run'
        self._backtest_cache = {}
        self._performance_cache = {}
        
        logger.info("AI选股回测服务初始化完成")
    
    @staticmethod
    def _simulate_sleeves(equities, initial_capital,
                          rebalancing_frequency='none',
                          commission_pct=0.0003, slippage_pct=0.0002,
                          min_commission=5.0, stamp_tax_pct=0.0005,
                          transfer_fee_pct=0.00001):
        """袖套组合模拟 (批次7: 再平衡配置此前是死配置, panel.mean
        是买入持有漂移却标"固定权重")。

        frequency: none=买入持有(权重漂移); daily=每 bar 回等权;
        monthly/quarterly=期末回等权, 期内漂移。返回
        (combined, panel, final_weights 实际期末权重)。
        统一日历: 袖套首 bar 前按现金 initial_capital 计。"""
        if not equities:
            raise ValueError("无袖套权益曲线")
        if rebalancing_frequency not in ('daily', 'monthly', 'quarterly', 'none'):
            raise ValueError(f"未知再平衡频率: {rebalancing_frequency!r}")
        cap = float(initial_capital)
        panel = pd.concat(equities, axis=1).sort_index()
        _raw = panel.copy()
        _fill_stats = {}
        for _c in _raw.columns:
            _s = _raw[_c]
            _first = _s.first_valid_index()
            _after = _s.loc[_first:] if _first is not None else _s
            _filled = int(_after.isna().sum())
            _tail = 0
            for _v in reversed(_after.tolist()):
                if pd.isna(_v): _tail += 1
                else: break
            _fill_stats[str(_c)] = {'filled_days': _filled, 'tail_filled_days': _tail,
                                    'total_days': int(len(_s)),
                                    'filled_ratio': (_filled / len(_s)) if len(_s) else 0.0}
        panel = panel.ffill().fillna(cap)
        panel.attrs['sleeve_fill_stats'] = _fill_stats
        n = panel.shape[1]
        if rebalancing_frequency == 'none':
            combined = panel.mean(axis=1)
            final = panel.iloc[-1]
            weights = (final / final.sum()).to_dict() if final.sum() else {}
            return combined, panel, {str(k): float(v) for k, v in weights.items()}
        # 袖套逐 bar 收益 (首 bar 相对初始资金)
        rets = panel.pct_change()
        if len(panel):
            rets.iloc[0] = panel.iloc[0] / cap - 1.0
        rets = rets.fillna(0.0)
        alloc = np.full(n, cap / n)
        combined_vals = []
        idx = panel.index
        for i in range(len(panel)):
            alloc = alloc * (1.0 + rets.iloc[i].values.astype(float))
            total = float(alloc.sum())
            combined_vals.append(total)
            # 期末再平衡: 下一 bar 进入新周期则回等权
            rebalance = False
            if rebalancing_frequency == 'daily':
                rebalance = True
            elif i + 1 < len(panel) and hasattr(idx[i], 'year'):
                cur, nxt = idx[i], idx[i + 1]
                if rebalancing_frequency == 'monthly':
                    rebalance = (cur.year, cur.month) != (nxt.year, nxt.month)
                else:  # quarterly
                    rebalance = (cur.year, (cur.month - 1) // 3) != \
                        (nxt.year, (nxt.month - 1) // 3)
            if rebalance and total > 0:
                # B12: per-leg CostModel fees (min commission, stamp
                # segments by date, transfer fee) + slippage on traded
                # legs; config rates threaded in, not hardcoded.
                from core.cost_model import CostModel as _CM
                _cm = _CM(commission_pct=commission_pct,
                          min_commission=min_commission,
                          slippage_pct=slippage_pct,
                          stamp_tax_pct=stamp_tax_pct,
                          transfer_fee_pct=transfer_fee_pct)
                _target = np.full(n, total / n)
                _delta = _target - alloc
                _cost = 0.0
                for _d in _delta:
                    if abs(_d) < 1e-9:
                        continue
                    _cost += _cm.fees(abs(_d), is_sell=_d < 0,
                                      trade_date=idx[i]).total
                    _cost += abs(_d) * slippage_pct
                alloc = _target * max(0.0, 1.0 - _cost / total)
                # B12: last-bar rebalance cost must enter the curve
                # (previously combined[-1] was pre-cost).
                combined_vals[-1] = float(alloc.sum())
        combined = pd.Series(combined_vals, index=idx)
        total = float(alloc.sum())
        weights = {str(c): float(alloc[j] / total) if total else 0.0
                   for j, c in enumerate(panel.columns)}
        return combined, panel, weights

    @staticmethod
    def _combine_sleeve_equities(equities, initial_capital,
                                 rebalancing_frequency='none', **cost_kw):
        combined, panel, _ = AISelectionBacktestService._simulate_sleeves(
            equities, initial_capital, rebalancing_frequency, **cost_kw)
        return combined, panel

    @classmethod
    def _aggregate_sleeve_results(cls, equities, sleeve_results,
                                  initial_capital, bench=None,
                                  rebalancing_frequency='monthly',
                                  **cost_kw):
        """组合曲线 + 指标全部由组合曲线重算(不抄最后一个袖套)。
        默认 monthly 与 AISelectionBacktestConfig 默认一致。"""
        combined, panel, final_weights = cls._simulate_sleeves(
            equities, initial_capital, rebalancing_frequency, **cost_kw)
        cap = float(initial_capital)
        rets = combined.pct_change()
        if len(combined):
            rets.iloc[0] = combined.iloc[0] / cap - 1.0
        rets = rets.dropna()
        from core import risk_metrics as _rm
        summary = _rm.summarize_returns(rets.values) if len(rets) else {}
        all_trades = []
        warnings = []
        for r in sleeve_results:
            if isinstance(r, dict):
                all_trades.extend(r.get('trades') or [])
                for w in (r.get('warnings') or []):
                    if w not in warnings:
                        warnings.append(w)
        profits = np.array(
            [t['trade_profit'] for t in all_trades
             if isinstance(t, dict) and 'trade_profit' in t
             and np.isfinite(t['trade_profit'])], dtype=float)
        win_rate = float((profits > 0).mean()) if len(profits) else 0.0
        gross_win = float(profits[profits > 0].sum()) if len(profits) else 0.0
        gross_loss = float(abs(profits[profits < 0].sum())) \
            if len(profits) else 0.0
        profit_factor = (float('inf') if gross_loss == 0 and gross_win > 0
                         else gross_win / gross_loss if gross_loss else 0.0)
        data = dict(sleeve_results[-1]) if sleeve_results else {}
        # 相对指标默认清零防抄最后袖套; 有基准曲线则对组合收益重算
        rel = {'beta': None, 'alpha': None, 'tracking_error': None,
               'information_ratio': None, 'treynor_ratio': None,
               'upside_capture': None, 'downside_capture': None,
               'benchmark_return': None, 'excess_return': None}
        _fill_stats = getattr(panel, 'attrs', {}).get('sleeve_fill_stats', {})
        _max_fill_ratio = max((v['filled_ratio'] for v in _fill_stats.values()), default=0.0)
        _tail_fill = max((v['tail_filled_days'] for v in _fill_stats.values()), default=0)
        if _max_fill_ratio > 0:
            warnings.append(f'袖套权益前向填充披露: 最大填充占比{_max_fill_ratio:.1%},尾部连续填充{_tail_fill}日,填充期收益恒0权重冻结,回撤/波动可能低估')
        _sleeve_degraded = bool(_max_fill_ratio > 0.2 or _tail_fill > 0)
        try:
            if bench is not None and len(bench) and 'close' in bench.columns:
                b = bench.copy()
                if 'date' in b.columns:
                    b = b.set_index(pd.to_datetime(b['date']))
                bench_close = b['close'].astype(float).sort_index()
                bench_close = bench_close[~bench_close.index.duplicated(
                    keep='last')].reindex(combined.index)
                _bench_filled = int(bench_close.isna().sum())
                _leading = 0
                for _v in bench_close.tolist():
                    if pd.isna(_v): _leading += 1
                    else: break
                rel['benchmark_coverage_days'] = int(bench_close.notna().sum())
                rel['benchmark_filled_days'] = _bench_filled
                rel['benchmark_leading_missing_days'] = _leading
                if _bench_filled:
                    warnings.append(
                        f'基准缺失{_bench_filled}日(前导缺失{_leading}日无法前向填充将丢弃,其余前向填充收益恒0),'
                        'beta/alpha/TE/IR系统性扭曲')
                bench_close = bench_close.ffill()
                if len(combined) and _bench_filled > 0.2 * len(combined):
                    # 填充超20%:相对指标不可信,置None不产出
                    rel = {k: (v if k.startswith('benchmark_') and k != 'benchmark_return' else None) for k, v in rel.items()}
                    raise ValueError('基准填充占比超20%,相对指标未评估')
                bench_rets = bench_close.pct_change()
                aligned = pd.concat(
                    [rets.rename('r'), bench_rets.rename('b')],
                    axis=1).dropna()
                # 首行双方同口径丢弃:组合首bar含相对初始资金收益,基准无前收不可比
                if len(aligned) and len(combined) and aligned.index[0] == combined.index[0]:
                    aligned = aligned.iloc[1:]
                _valid_bench = bench_close.dropna()
                if len(_valid_bench) >= 2 and float(_valid_bench.iloc[0]) > 0:
                    rel['benchmark_return'] = float(_valid_bench.iloc[-1] / _valid_bench.iloc[0] - 1.0)
                    _tot = float(combined.iloc[-1] / cap - 1.0) if len(combined) else None
                    rel['excess_return'] = (_tot - rel['benchmark_return']) if _tot is not None else None
                if len(aligned) > 2 and aligned['b'].std() > 0:
                    beta, alpha = _rm.beta_alpha(
                        aligned['r'].values, aligned['b'].values)
                    active = aligned['r'] - aligned['b']
                    te = float(active.std() * np.sqrt(252))
                    rel.update({
                        'beta': float(beta), 'alpha': float(alpha),
                        'tracking_error': te,
                        'information_ratio': float(
                            active.mean() * 252 / te) if te > 0 else None,
                    })
        except Exception as e:
            logger.warning(f"组合相对指标重算失败/未评估: {e}")
        data.update({
            'equity_curve': combined,
            'sleeve_panel': panel,
            'per_symbol_count': len(equities),
            # 实际期末权重 (漂移后), 目标权重另列 (批次7)
            'sleeve_weights': final_weights,
            'sleeve_target_weights': {str(c): 1.0 / len(equities)
                                      for c in panel.columns},
            'rebalancing_frequency': rebalancing_frequency,
            'final_equity': float(combined.iloc[-1]) if len(combined)
            else cap,
            'total_return': float(combined.iloc[-1] / cap - 1.0)
            if len(combined) else 0.0,
            'annualized_return': float(summary.get('annualized_return', 0.0)),
            'volatility': float(summary.get('volatility', 0.0)),
            'sharpe_ratio': float(summary.get('sharpe_ratio', 0.0)),
            'sortino_ratio': float(summary.get('sortino_ratio', 0.0)),
            'calmar_ratio': float(summary.get('calmar_ratio', 0.0)),
            'max_drawdown': float(summary.get('max_drawdown', 0.0)),
            'max_drawdown_duration': int(
                summary.get('max_drawdown_duration', 0) or 0),
            'downside_deviation': float(
                summary.get('downside_deviation', 0.0)),
            'var_95': float(summary.get('var_95', 0.0)),
            'cvar_95': float(summary.get('cvar_95', 0.0)),
            'var_99': float(summary.get('var_99', 0.0)),
            'cvar_99': float(summary.get('cvar_99', 0.0)),
            'omega_ratio': float(summary.get('omega_ratio', 0.0)),
            'win_rate': win_rate,
            'profit_factor': profit_factor,
            'trades': all_trades,
            'total_trades': len(all_trades),
            'warnings': warnings,
            'sleeve_fill_stats': _fill_stats,
            'sleeve_max_filled_ratio': _max_fill_ratio,
            'sleeve_tail_filled_days': _tail_fill,
            'sleeve_fill_degraded': _sleeve_degraded,
            'metrics_source': f'combined_{rebalancing_frequency}_rebalance_unified_calendar',
            **rel,
        })
        return data

    @property
    def _last_universe_metadata(self):
        tls = self.__dict__.get('_tls')
        if tls is None:
            tls = threading.local(); self.__dict__['_tls'] = tls
        return getattr(tls, 'universe_metadata', None)

    @_last_universe_metadata.setter
    def _last_universe_metadata(self, value):
        tls = self.__dict__.get('_tls')
        if tls is None:
            tls = threading.local(); self.__dict__['_tls'] = tls
        tls.universe_metadata = value

    def run_backtest(self,
                     user_id: str,
                     stock_selection_criteria: StockSelectionCriteria,
                     selection_strategy: SelectionStrategy,
                     start_date: datetime,
                     end_date: datetime,
                     personalized: bool = True,
                     backtest_config: Optional[AISelectionBacktestConfig] = None, score_as_of=None) -> AISelectionBacktestResult:
        """
        运行AI选股回测
        
        Args:
            user_id: 用户ID
            stock_selection_criteria: 选股标准
            selection_strategy: 选股策略
            start_date: 回测开始日期
            end_date: 回测结束日期
            personalized: 是否使用个性化
            backtest_config: 回测配置
            
        Returns:
            AI选股回测结果
        """
        from core.bool_parsing import strict_bool as _sb
        personalized = _sb(personalized)
        try:
            start_time = datetime.now()
            logger.info(f"开始AI选股回测 - 用户: {user_id}, 策略: {selection_strategy.value}")
            
            if not isinstance(user_id, str) or not user_id.strip():
                raise ValueError('user_id须非空字符串')
            if not isinstance(start_date, datetime) or not isinstance(end_date, datetime) \
                    or start_date > end_date:
                raise ValueError('start_date/end_date须datetime且start<=end')
            # 1. 准备回测配置:深拷贝不改调用方对象(活引用),日期不一致拒绝
            import copy as _copy_cfg
            backtest_config = _copy_cfg.deepcopy(
                backtest_config if backtest_config is not None
                else AISelectionBacktestConfig())
            for _attr, _param in (('start_date', start_date), ('end_date', end_date)):
                _cfg_v = getattr(backtest_config, _attr, None)
                if _cfg_v is None:
                    setattr(backtest_config, _attr, _param)
                else:
                    _cfg_d = (_cfg_v.date() if isinstance(_cfg_v, datetime)
                              else datetime.fromisoformat(str(_cfg_v).strip()).date()
                              if isinstance(_cfg_v, str) else _cfg_v)
                    if _cfg_d != _param.date():
                        raise ValueError(
                            f'backtest_config.{_attr}与参数不一致: {_cfg_v!r} vs {_param!r}')
            
            # 2. 获取个性化选股标准（如果启用个性化）
            _personalized_degraded = bool(personalized and not self.personalization_engine)
            if personalized and self.personalization_engine:
                import uuid as _uuid
                personalized_criteria = self.personalization_engine.create_personalized_criteria(
                    user_id=user_id, base_criteria=stock_selection_criteria,
                    session_id=f"backtest_{_uuid.uuid4().hex[:16]}")
                logger.info(f"使用个性化选股标准，用户: {user_id}")
            else:
                personalized_criteria = stock_selection_criteria
                logger.info("使用基础选股标准" + ("(个性化引擎缺失已降级)" if _personalized_degraded else ""))
            
            # 3. 获取回测数据
            historical_data = self._get_historical_data(
                start_date, end_date, backtest_config.benchmark_symbol
            )
            
            if historical_data is None or historical_data.empty:
                raise ValueError(f"无法获取回测数据，日期范围: {start_date} 到 {end_date}")
            
            # 4. 生成AI选股信号
            ai_signals = self._generate_ai_selection_signals(
                user_id=user_id,
                criteria=personalized_criteria,
                strategy=selection_strategy,
                data=historical_data,
                start_date=start_date,
                end_date=end_date,
                score_as_of=score_as_of
            )
            
            # 5. 逐股回测后等权组合（禁止多股面板喂单股引擎串股;
            # 基准股不进袖套, 无非基准标的直接报错不拿基准凑数）
            bench = historical_data[historical_data['symbol'] == backtest_config.benchmark_symbol]
            symbols = [x for x in ai_signals['symbol'].dropna().unique()
                       if x != backtest_config.benchmark_symbol]
            if not symbols:
                raise ValueError("无非基准可回测标的（信号只有基准股）")
            equities=[]; sleeve_results=[]; _dropped=[]
            for sym in symbols:
                sub = ai_signals[ai_signals['symbol']==sym].sort_values('date')
                if len(sub)<2:
                    _dropped.append({'symbol': sym, 'reason': 'insufficient_bars'})
                    continue
                try:
                    r = self.unified_engine.run_backtest(data=sub, signal_col='ai_signal', price_col='close',
                    initial_capital=backtest_config.initial_capital, position_size=backtest_config.position_size,
                    commission_pct=backtest_config.commission_pct, slippage_pct=backtest_config.slippage_pct,
                    min_commission=backtest_config.min_commission, stop_loss_pct=backtest_config.stop_loss_pct,
                    take_profit_pct=backtest_config.take_profit_pct, max_holding_periods=backtest_config.max_holding_periods,
                        enable_compound=backtest_config.enable_compound, benchmark_data=bench)
                except Exception as _se:
                    _dropped.append({'symbol': sym, 'reason': f'engine_error:{_se}'})
                    continue
                eq = r.get('equity_curve') if isinstance(r,dict) else None
                if eq is not None and len(eq):
                    equities.append(eq.rename(sym)); sleeve_results.append(r)
                else:
                    _dropped.append({'symbol': sym, 'reason': 'no_equity_curve'})
            if not equities: raise ValueError("无可回测标的（逐股数据不足）")
            backtest_result_data = self._aggregate_sleeve_results(
                equities, sleeve_results,
                backtest_config.initial_capital, bench=bench,
                rebalancing_frequency=backtest_config.rebalancing_frequency,
                commission_pct=backtest_config.commission_pct,
                slippage_pct=backtest_config.slippage_pct,
                min_commission=backtest_config.min_commission)

            # 6. 计算AI选股特有指标
            ai_selection_metrics = self._calculate_ai_selection_metrics(
                self._build_backtest_dataframe(backtest_result_data),
                ai_signals,
                historical_data
            )
            universe_metadata = getattr(
                self, '_last_universe_metadata', None) or \
                survivorship_bias_metadata(
                    pool_source='hardcoded_fixed_pool',
                    selection_date=start_date, hardcoded_pool=True)
            if isinstance(ai_selection_metrics, dict):
                ai_selection_metrics['degraded'] = bool(getattr(ai_signals, 'attrs', {}).get('degraded')) or bool(getattr(personalized_criteria,'degraded',False)) or _personalized_degraded
                _reasons = []
                if _personalized_degraded:
                    _reasons.append('personalization_engine_missing')
                _sr = getattr(ai_signals, 'attrs', {}).get('degraded_reason')
                if _sr:
                    _reasons.append(str(_sr))
                if backtest_result_data.get('sleeve_fill_degraded'):
                    _reasons.append('sleeve_equity_forward_fill')
                    ai_selection_metrics['degraded'] = True
                if _dropped:
                    # 袖套丢弃即降级:99/100 丢弃不得 degraded=False
                    _reasons.append(f'sleeves_dropped:{len(_dropped)}/{len(symbols)}')
                    ai_selection_metrics['degraded'] = True
                ai_selection_metrics['degraded_reason'] = ';'.join(_reasons) or None
                ai_selection_metrics['sleeve_fill_stats'] = backtest_result_data.get('sleeve_fill_stats')
                ai_selection_metrics['trade_records'] = backtest_result_data.get('trades') or []
                ai_selection_metrics['pit_flags'] = getattr(ai_signals, 'attrs', {}).get('pit_flags')
                ai_selection_metrics['sleeves_requested'] = len(symbols)
                ai_selection_metrics['sleeves_included'] = len(equities)
                ai_selection_metrics['sleeves_dropped'] = _dropped
                ai_selection_metrics['survivorship_bias_warning'] = \
                    universe_metadata['survivorship_bias_warning']
                ai_selection_metrics['universe_metadata'] = universe_metadata
            
            # 7. 计算个性化影响（如果启用个性化）
            personalization_impact = None
            if personalized and self.personalization_engine:
                personalization_impact = self._calculate_personalization_impact(
                    user_id, self._build_backtest_dataframe(backtest_result_data)
                )
            
            # 8. 蒙特卡洛模拟（如果启用）
            monte_carlo_results = None
            if backtest_config.enable_monte_carlo:
                monte_carlo_results = self._run_monte_carlo_simulation(
                    ai_signals, backtest_config, historical_data
                )
                if not monte_carlo_results:
                    monte_carlo_results = {'available': False, 'simulations_count': 0,
                                           'reason': 'empty_monte_carlo_result'}
            
            # 9. 压力测试（如果启用）
            stress_test_results = None
            if backtest_config.enable_stress_test:
                stress_test_results = self._run_stress_test(
                    self._build_backtest_dataframe(backtest_result_data), historical_data
                )
            
            # 10. 因子归因分析
            factor_attribution = self._calculate_factor_attribution(
                self._build_backtest_dataframe(backtest_result_data), ai_signals
            )
            
            # 11. 构建结果
            execution_time = (datetime.now() - start_time).total_seconds()
            total_simulations = int((monte_carlo_results or {}).get('simulations_count', 0) or 0)  # 实际成功数,不报配置满额
            
            result = AISelectionBacktestResult(
                backtest_result=self._build_backtest_dataframe(backtest_result_data),
                unified_risk_metrics=self._extract_risk_metrics(backtest_result_data),
                benchmark_data=historical_data[historical_data['symbol'] == backtest_config.benchmark_symbol],
                ai_selection_metrics=ai_selection_metrics,
                personalization_impact=personalization_impact,
                selection_accuracy=self._calculate_selection_accuracy(ai_signals),
                recommendation_quality=self._calculate_recommendation_quality(ai_signals),
                monte_carlo_results=monte_carlo_results,
                stress_test_results=stress_test_results,
                factor_attribution=factor_attribution,
                backtest_config=backtest_config,
                calculation_timestamp=datetime.now(),
                execution_time=execution_time,
                total_simulations=total_simulations,
                survivorship_bias_warning=(
                    universe_metadata['survivorship_bias_warning']),
                universe_metadata=universe_metadata
            )
            
            # 12. 保存回测结果到数据库
            if not self._save_backtest_result(user_id, result):
                logger.warning("AI选股回测结果未落库(degraded,结果仅内存返回)")
                if isinstance(result.ai_selection_metrics, dict):
                    result.ai_selection_metrics['persisted'] = False
                    result.ai_selection_metrics['degraded'] = True
                    _pr = result.ai_selection_metrics.get('degraded_reason')
                    result.ai_selection_metrics['degraded_reason'] = \
                        ((_pr + ';') if _pr else '') + 'persist_failed'
            elif isinstance(result.ai_selection_metrics, dict):
                result.ai_selection_metrics['persisted'] = True
            
            logger.info(f"AI选股回测完成 - 执行时间: {execution_time:.2f}秒")
            return result
            
        except Exception as e:
            logger.error(f"AI选股回测失败: {e}")
            logger.error(traceback.format_exc())
            raise
    
    def _build_backtest_dataframe(self, result_dict: Dict[str, Any]) -> pd.DataFrame:
        """从统一回测引擎返回的扁平字典构建包含returns列的DataFrame"""
        equity_curve = result_dict.get('equity_curve')
        if equity_curve is not None and len(equity_curve) > 1:
            returns = equity_curve.pct_change().dropna()
            df = pd.DataFrame({'returns': returns})
            df.index.name = 'date'
            return df
        return pd.DataFrame(columns=['returns'])
    
    def _extract_risk_metrics(self, result_dict: Dict[str, Any]) -> UnifiedRiskMetrics:
        """从统一回测引擎返回的扁平字典提取UnifiedRiskMetrics对象"""
        field_names = {f.name for f in UnifiedRiskMetrics.__dataclass_fields__.values()}
        metrics_kwargs = {k: v for k, v in result_dict.items() if k in field_names}
        return UnifiedRiskMetrics(**metrics_kwargs)
    
    def _record_universe_coverage(self, df, requested_symbols):
        try:
            _actual = sorted(str(x) for x in df['symbol'].dropna().unique()) if 'symbol' in df.columns else []
            _dates = pd.to_datetime(df['date'], errors='coerce') if 'date' in df.columns else pd.Series([], dtype='datetime64[ns]')
            self._last_universe_metadata.update({
                'requested_symbols': list(requested_symbols),
                'actual_symbols': _actual,
                'actual_symbol_count': len(_actual),
                'missing_symbols': [s for s in requested_symbols if s not in _actual],
                'actual_start_date': _dates.min().isoformat() if len(_dates.dropna()) else None,
                'actual_end_date': _dates.max().isoformat() if len(_dates.dropna()) else None,
            })
        except Exception as e:
            self._last_universe_metadata['coverage_error'] = str(e)

    def _get_historical_data(self, 
                           start_date: datetime, 
                           end_date: datetime, 
                           benchmark_symbol: str) -> Optional[pd.DataFrame]:
        """获取历史数据（硬编码固定股票池，幸存者偏差见 universe_metadata）"""
        try:
            symbols = ['000001', '000002', '600000', '600036', benchmark_symbol]
            self._last_universe_metadata = survivorship_bias_metadata(
                pool_source='hardcoded_fixed_pool',
                selection_date=start_date,
                candidate_count=len(symbols),
                hardcoded_pool=True)
            self._last_universe_metadata.update({
                'symbols': list(symbols),
                'benchmark_symbol': benchmark_symbol,
                'backtest_start_date': pd.Timestamp(start_date).isoformat(),
                'backtest_end_date': pd.Timestamp(end_date).isoformat(),
            })
            logger.warning(
                "幸存者偏差警告: 历史回测使用硬编码股票池 "
                f"{symbols}，成分生效日未知(None)，无 PIT 历史成分数据，"
                "结果不得当作无偏历史绩效")
            data_list = []

            if self.database_service:
                placeholders = ','.join(['?' for _ in symbols])
                query = f"""
                SELECT symbol, date, open, high, low, close, volume, amount
                FROM daily_price_data
                WHERE symbol IN ({placeholders})
                AND date BETWEEN ? AND ?
                ORDER BY symbol, date
                """
                try:
                    results = self.database_service.execute_query(
                        query,
                        symbols + [start_date.strftime('%Y-%m-%d'), end_date.strftime('%Y-%m-%d')],
                        pool_name="analytics_duckdb"
                    )
                    if results:
                        historical_data = pd.DataFrame(results)
                        self._record_universe_coverage(historical_data, symbols)
                        logger.info(f"从数据库获取历史数据完成 - {len(historical_data)}条记录")
                        return historical_data
                except Exception as db_err:
                    logger.warning(f"数据库查询历史数据失败: {db_err}")

            try:
                from core.containers import get_service_container
                from core.services.stock_service import StockService
                container = get_service_container()
                if container:
                    stock_service = container.resolve(StockService)
                    if stock_service:
                        total_days = (end_date - start_date).days + 1
                        # fallback: 仅5个硬编码symbol，且仅在数据库批量查询失败时执行，非热路径
                        for symbol in symbols:
                            kdata = stock_service.get_stock_data(symbol, period='D', count=total_days)
                            if kdata is not None and not kdata.empty:
                                kdata = kdata.copy()
                                kdata['symbol'] = symbol
                                kdata['date'] = pd.to_datetime(kdata.index)
                                kdata_filtered = kdata[(kdata['date'] >= start_date) & (kdata['date'] <= end_date)]
                                if not kdata_filtered.empty:
                                    data_list.append(kdata_filtered)
                        if data_list:
                            historical_data = pd.concat(data_list, ignore_index=True)
                            self._record_universe_coverage(historical_data, symbols)
                            logger.info(f"从StockService获取历史数据完成 - {len(historical_data)}条记录")
                            return historical_data
            except Exception as stock_err:
                logger.warning(f"StockService获取历史数据失败: {stock_err}")

            logger.warning("无法获取真实历史数据，返回空结果")
            return None

        except Exception as e:
            logger.error(f"获取历史数据失败: {e}")
            return None
    
    def _generate_ai_selection_signals(self,
                                     user_id: str,
                                     criteria: Union[StockSelectionCriteria, PersonalizedSelectionCriteria],
                                     strategy: SelectionStrategy,
                                     data: pd.DataFrame,
                                     start_date: datetime,
                                     end_date: datetime,
                                     score_as_of=None,
                                     score_valid_days: int = 10) -> pd.DataFrame:
        """生成AI选股信号 (point-in-time).

        select_stocks() returns *current* scores. Applying them to every
        historical bar is lookahead/backfill. Scores only take effect on
        bars >= score_as_of; with no score_as_of they are treated as known
        today, so a purely historical window gets zero signals and an
        explicit flag instead of fabricated alpha. Pass score_as_of (date
        the scores were actually computed) for a valid historical run.
        Scores also EXPIRE: they are only valid for score_valid_days
        calendar days after score_as_of (a stale score applied forever
        fabricates persistent alpha)."""
        try:
            logger.info(f"生成AI选股信号 - 策略: {strategy.value}")

            data_filtered = data[(data['date'] >= start_date) & (data['date'] <= end_date)].copy()

            stock_scores = {}
            _ai_degraded = None
            if self.ai_selection_service:
                try:
                    result = self.ai_selection_service.select_stocks(
                        criteria=criteria,
                        strategy=strategy
                    )
                    if __import__("core.bool_parsing",fromlist=["strict_bool"]).strict_bool(result.get("success")) and result.get("data"):
                        stock_scores = result["data"].get("stock_scores", {})
                        if result.get("degraded"):
                            _ai_degraded = 'ai_selection_degraded'
                        logger.info(f"AI选股服务返回 {len(stock_scores)} 只股票的评分")
                    else:
                        _ai_degraded = f"ai_selection_failed:{result.get('error', '未知错误')}"
                        logger.warning(f"AI选股服务返回失败: {result.get('error', '未知错误')}")
                except Exception as ai_err:
                    _ai_degraded = f'ai_selection_exception:{ai_err}'
                    logger.warning(f"调用AI选股服务失败: {ai_err}")
            else:
                _ai_degraded = 'ai_selection_service_missing'

            from core.quant_rules import parse_date as _pd_date
            _as_of = _pd_date(score_as_of) if score_as_of is not None else None
            # 评分域/身份/重叠/as_of/valid_days 校验:Inf/越域/零重叠/
            # 未来 as_of 不得买入且须 degraded
            _score_issues = []
            if not isinstance(stock_scores, dict):
                stock_scores = {}; _score_issues.append('stock_scores_not_dict')
            _valid_days_ok = (isinstance(score_valid_days, int)
                              and not isinstance(score_valid_days, bool)
                              and 0 <= score_valid_days <= 365)
            if not _valid_days_ok:
                _score_issues.append('invalid_score_valid_days')
            _end_d = end_date.date() if hasattr(end_date, 'date') else end_date
            _start_d = start_date.date() if hasattr(start_date, 'date') else start_date
            if _as_of is not None and (_as_of > _end_d or _as_of > __import__('datetime').date.today()):
                _score_issues.append('score_as_of_future')
            from core.symbol_identity import canonical_key as _ck_ai
            _norm_scores = {}
            for _k, _v in list(stock_scores.items()):
                _ck = _ck_ai(_k)
                if _ck is None or isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not __import__('math').isfinite(float(_v)) \
                        or not (0 <= float(_v) <= 100):
                    _score_issues.append(f'invalid_score:{_k}')
                    continue
                if _ck in _norm_scores and _norm_scores[_ck] != float(_v):
                    _score_issues.append(f'score_identity_conflict:{_k}')
                    _norm_scores.pop(_ck, None)
                    continue
                _norm_scores[_ck] = float(_v)
            stock_scores = _norm_scores
            _data_keys = data_filtered['symbol'].map(lambda _x: _ck_ai(_x))
            _overlap = set(_data_keys.dropna().unique()) & set(stock_scores)
            if stock_scores and not _overlap:
                _score_issues.append('score_zero_overlap')
            if _score_issues:
                _ai_degraded = ';'.join([_ai_degraded] if _ai_degraded else []) + \
                    (';' if _ai_degraded else '') + ';'.join(sorted(set(_score_issues)))
            _raw = _data_keys.map(stock_scores)
            # R8: 选股评分量纲 0-100, 阈值按 0-1; 归一化防恒买入永不卖出
            if _raw.notna().any() and float(_raw.max()) > 1.0:
                _raw = _raw / 100.0
            if _as_of is None:
                if stock_scores:
                    logger.warning("AI选股评分无score_as_of: 当前评分不得回填历史, 历史信号置0 (point-in-time)")
                data_filtered['score'] = 0.0
                data_filtered['pit_flag'] = 'score_as_of_missing_zeroed'
                _valid = pd.Series(False, index=data_filtered.index)
            elif not _valid_days_ok or 'score_as_of_future' in (_ai_degraded or ''):
                data_filtered['score'] = 0.0
                data_filtered['pit_flag'] = 'score_invalid_zeroed'
                _valid = pd.Series(False, index=data_filtered.index)
            else:
                _dates = pd.to_datetime(data_filtered['date']).dt.date
                from datetime import timedelta as _td
                _expiry = _as_of + _td(days=int(score_valid_days))
                _in_window = (_dates >= _as_of) & (_dates <= _expiry)
                _valid = _raw.notna() & _in_window
                data_filtered['score'] = _raw.where(_in_window, 0.0).fillna(0.0)
                data_filtered['pit_flag'] = np.where(
                    _dates > _expiry, 'score_expired_zeroed',
                    'point_in_time_ok')
            # Q3: missing/zeroed score is NO signal (0), not a sell (-1).
            # Only a genuine scored 0<score<0.3 is bearish.
            data_filtered['ai_signal'] = np.select(
                [_valid & (data_filtered['score'] > 0.6),
                 _valid & (data_filtered['score'] > 0)
                 & (data_filtered['score'] < 0.3)],
                [1, -1],
                default=0
            )
            data_filtered['signal_strength'] = data_filtered['score'].abs()
            data_filtered['confidence'] = data_filtered['score']

            signal_df = data_filtered[['date', 'symbol', 'open', 'high', 'low', 'close',
                                        'volume', 'ai_signal', 'signal_strength', 'confidence', 'pit_flag']].copy()
            signal_df.attrs['degraded'] = bool(_ai_degraded) or not stock_scores
            signal_df.attrs['degraded_reason'] = _ai_degraded or ('no_stock_scores' if not stock_scores else None)
            signal_df.attrs['pit_flags'] = sorted(set(data_filtered['pit_flag'].astype(str)))
            signal_df.attrs['score_overlap_count'] = len(_overlap)
            signal_df.attrs['score_as_of'] = str(_as_of) if _as_of else None
            logger.info(f"生成AI选股信号完成 - {len(signal_df)}条记录")
            return signal_df

        except Exception as e:
            logger.error(f"生成AI选股信号失败: {e}")
            empty_data = data[(data['date'] >= start_date) & (data['date'] <= end_date)].copy()
            empty_data['ai_signal'] = 0
            empty_data['signal_strength'] = 0
            empty_data['confidence'] = 0
            empty_data['pit_flag'] = 'signal_generation_failed'
            empty_data.attrs['degraded'] = True
            empty_data.attrs['degraded_reason'] = f'signal_generation_failed:{e}'
            return empty_data
    
    def _generate_single_stock_signal(self,
                                    symbol: str,
                                    row: pd.Series,
                                    criteria: Union[StockSelectionCriteria, PersonalizedSelectionCriteria],
                                    strategy: SelectionStrategy,
                                    score: float = 0.0) -> int:
        """为单只股票生成信号"""
        try:
            import math as _m
            if score is None or not _m.isfinite(float(score)):
                self.last_signal_error = f"score非法: {score!r}"
                return 0
            if score > 0.6:
                return 1
            elif 0 < score < 0.3:  # score=0/missing = no signal, not sell
                return -1
            else:
                return 0

        except Exception as e:
            logger.error(f"生成单股票信号失败: {e}")
            self.last_signal_error = str(e)
            return 0
    
    @staticmethod
    def _signal_domain_stats(ai_signals, cols=('ai_signal','confidence','signal_strength')):
        """信号域校验:ai_signal∈{-1,0,1},confidence/signal_strength
        ∈[0,1]有限。返回 (valid_mask, invalid_counts)。"""
        import math as _m
        n = len(ai_signals)
        invalid = {}
        valid = pd.Series(True, index=ai_signals.index)
        _domains = {'ai_signal': (-1, 1), 'confidence': (0, 1),
                    'signal_strength': (0, 1)}
        for col in cols:
            lo, hi = _domains[col]
            if col not in ai_signals.columns:
                invalid[col] = n
                valid &= False
                continue
            vals = pd.to_numeric(ai_signals[col], errors='coerce')
            ok = vals.notna() & np.isfinite(vals.astype(float)) \
                & (vals >= lo) & (vals <= hi)
            if col == 'ai_signal':
                ok &= vals.isin([-1, 0, 1])
            if ai_signals[col].dtype == bool:
                ok &= False
            invalid[col] = int((~ok).sum())
            valid &= ok
        return valid, invalid

    def _calculate_ai_selection_metrics(self,
                                      backtest_result: pd.DataFrame,
                                      ai_signals: pd.DataFrame,
                                      historical_data: pd.DataFrame) -> Dict[str, Any]:
        """AI选股指标:坏点计数披露,只在有效信号上算比率(∈[0,1])。"""
        try:
            if ai_signals is None or len(ai_signals) == 0:
                return {'available': False, 'degraded': True,
                        'reason': 'no_signals'}
            valid, invalid = self._signal_domain_stats(
                ai_signals, cols=('ai_signal', 'confidence'))
            _svalid, _sinvalid = self._signal_domain_stats(
                ai_signals, cols=('signal_strength',))
            invalid.update(_sinvalid)
            sig = ai_signals[valid]
            _ssig = ai_signals[_svalid]
            metrics = {'available': bool(len(sig)),
                       'degraded': bool(any(invalid.values())),
                       'invalid_counts': invalid,
                       'valid_signals': int(len(sig)),
                       'total_signals': int(len(ai_signals))}
            if not len(sig):
                metrics['reason'] = 'all_signals_invalid'
                return metrics
            metrics['signal_distribution'] = {
                int(k): int(v) for k, v in sig['ai_signal'].value_counts().items()}
            metrics['signal_density'] = float((sig['ai_signal'] != 0).mean())
            metrics['avg_confidence'] = float(sig['confidence'].mean())
            metrics['confidence_std'] = float(sig['confidence'].std()) if len(sig) > 1 else 0.0
            metrics['high_confidence_signals'] = int((sig['confidence'] > 0.8).sum())
            metrics['avg_signal_strength'] = float(_ssig['signal_strength'].mean()) if len(_ssig) else None
            metrics['signal_strength_std'] = float(_ssig['signal_strength'].std()) if len(_ssig) > 1 else (0.0 if len(_ssig) else None)
            if 'symbol' in sig.columns and 'date' in sig.columns:
                _periods = sig['date'].nunique()
                metrics['selection_diversity'] = (
                    float(sig['symbol'].nunique() / _periods) if _periods else None)
            else:
                metrics['selection_diversity'] = None
            if 'industry' in sig.columns:
                active = sig[sig['ai_signal'] != 0]
                if len(active):
                    w = active['industry'].value_counts(normalize=True)
                    metrics['industry_concentration'] = float(np.sum(w ** 2))
                else:
                    metrics['industry_concentration'] = None
            else:
                metrics['industry_concentration'] = None
            return metrics
        except Exception as e:
            logger.error(f"计算AI选股指标失败: {e}")
            return {'available': False, 'degraded': True, 'reason': str(e)}

    def _calculate_personalization_impact(self,
                                        user_id: str,
                                        backtest_result: pd.DataFrame) -> Dict[str, Any]:
        """计算个性化影响"""
        try:
            impact = {}
            
            # 获取用户画像
            if self.personalization_engine:
                profile = self.personalization_engine.get_investment_profile(user_id)
                if profile:
                    impact['user_experience_level'] = profile.investment_experience.value
                    impact['risk_tolerance_score'] = profile.risk_tolerance_score
                    impact['investment_horizon'] = profile.investment_horizon
                    impact['investment_style'] = profile.investment_style
                    
                    # 计算个性化调整效果
                    base_performance = backtest_result['returns'].mean() * 252  # 年化收益
                    impact['base_performance'] = base_performance

                    # Q6: no fabricated bonus. Personalization benefit
                    # is only measurable by an A/B run (personalized vs
                    # base criteria on the same window); until then it
                    # is explicitly unmeasured, not invented from the
                    # profile (experience/risk coefficients were made up).
                    impact['personalization_bonus'] = None
                    impact['adjusted_performance'] = None
                    impact['personalization_measured'] = False
                    impact['note'] = ('个性化收益未实测: 需同窗口个性化vs'
                                      '基准A/B回测, 不按画像系数编造')
            
            logger.info("个性化影响计算完成")
            return impact
            
        except Exception as e:
            logger.error(f"计算个性化影响失败: {e}")
            return {}
    
    @staticmethod
    def _benchmark_return(ai_signals, historical_data, config):
        """基准总收益: 优先 historical_data 基准行, 其次信号表基准行。
        无基准数据返回 None(超越概率不可算, 不拿固定 10% 冒充)。"""
        for frame in (historical_data, ai_signals):
            if frame is None or len(frame) == 0 or \
                    'symbol' not in frame.columns or \
                    'close' not in frame.columns:
                continue
            bench = frame[frame['symbol'].astype(str) == str(getattr(config, 'benchmark_symbol', '000300'))]
            if len(bench) < 2:
                continue
            # 同码混市场/资产类型:身份列多值整批未评估,不混票算假基准
            for _idc in ('market','asset_type','exchange','board'):
                if _idc in bench.columns and bench[_idc].dropna().astype(str).nunique()>1:
                    bench=None; break
            if bench is None: continue
            _dcol=next((c for c in ('date','datetime','timestamp','trade_date') if c in bench.columns),None)
            if _dcol:
                _dts=pd.to_datetime(bench[_dcol],errors='coerce')
                if _dts.isna().any() or _dts.duplicated().any(): continue
                bench=bench.assign(_d=_dts).sort_values('_d')
            closes=pd.to_numeric(bench['close'],errors='coerce')
            import numpy as _npb
            if closes.isna().any() or not _npb.isfinite(closes).all() or (closes<=0).any():
                continue
            if len(closes) >= 2:
                return float(closes.iloc[-1] / closes.iloc[0] - 1.0)
        return None

    def _run_monte_carlo_simulation(self,
                                  ai_signals: pd.DataFrame,
                                  config: AISelectionBacktestConfig,
                                  historical_data: pd.DataFrame) -> Dict[str, Any]:
        """蒙特卡洛: 剔除基准股, 信号变化噪声只取同股内 diff
        (旧实现整表 diff 跨股边界制造假变化), 期末强平补全成本,
        超越概率对基准收益计算(旧实现对固定 +10%)。"""
        try:
            _sims = getattr(config, 'monte_carlo_simulations', None)
            if isinstance(_sims, bool) or not isinstance(_sims, int) \
                    or not (1 <= _sims <= 10000):
                return {'available': False, 'simulations_count': 0,
                        'error': f'monte_carlo_simulations须1..10000: {_sims!r}'}
            _block_raw = getattr(config, 'mc_noise_block_bars', 5)
            if isinstance(_block_raw, bool) or not isinstance(_block_raw, int) \
                    or not (1 <= _block_raw <= 250):
                return {'available': False, 'simulations_count': 0,
                        'error': f'mc_noise_block_bars须1..250正整数: {_block_raw!r}'}
            # 预算估算:次数×信号行数超预算拒绝,不跑到一半耗尽
            _budget_cells = _sims * max(len(ai_signals), 1)
            if _budget_cells > 50_000_000:
                return {'available': False, 'simulations_count': 0,
                        'error': f'蒙特卡洛预算超限: {_sims}次×{len(ai_signals)}行={_budget_cells}格>50000000',
                        'budget_cells': _budget_cells}
            logger.info(f"开始蒙特卡洛模拟 - {config.monte_carlo_simulations}次")
            signals = ai_signals[
                ai_signals['symbol'] != getattr(config, 'benchmark_symbol', '000300')].copy()
            if signals.empty:
                logger.warning("剔除基准股后无信号, 无法蒙特卡洛模拟")
                return {'available': False, 'simulations_count': 0,
                        'reason': 'no_signals_after_benchmark_exclusion'}
            signals = signals.sort_values(['symbol', 'date'])
            # 跨股 diff 边界修复: groupby 内 diff, 每股首行 NaN 剔除
            signal_changes = signals.groupby('symbol')['ai_signal'] \
                .diff().dropna().values
            if len(signal_changes) == 0:
                logger.warning("信号变化数据不足，无法进行蒙特卡洛模拟")
                return {'available': False, 'simulations_count': 0,
                        'reason': 'insufficient_signal_changes'}
            simulation_results = []
            signal_changes_list = signal_changes.tolist()
            rng = random.Random(42)
            # Block noise: iid per-bar noise destroys signal
            # persistence (real signals persist for days; iid flips
            # fabricate turnover and unrealistic paths). Noise is
            # drawn per symbol per BLOCK of bars and held constant
            # within the block, preserving run-length structure.
            _block = _block_raw
            _sym = signals['symbol'].values
            _pos_in_sym = signals.groupby('symbol').cumcount().values
            _block_id = np.array(
                [f"{a}:{b // _block}" for a, b in zip(_sym, _pos_in_sym)])
            _unique_blocks = list(dict.fromkeys(_block_id))
            for i in range(config.monte_carlo_simulations):
                perturbed_signals = signals.copy()
                _block_noise = {b: rng.choice(signal_changes_list)
                                for b in _unique_blocks}
                noise = np.array([_block_noise[b] for b in _block_id],
                                 dtype=float)
                perturbed_signals['ai_signal'] = np.sign(np.clip(
                    perturbed_signals['ai_signal'].astype(float) + noise,
                    -1, 1))
                simulation_result = self._run_simplified_backtest(
                    perturbed_signals, historical_data, config
                )
                simulation_results.append(simulation_result)
            _failed_sims = [r for r in simulation_results if not r.get('available', True)]
            simulation_results = [r for r in simulation_results if r.get('available', True)]
            if not simulation_results:
                return {'available': False, 'simulations_count': 0,
                        'failed_simulations': len(_failed_sims),
                        'error': 'all monte carlo simulations failed'}
            returns = [r['total_return'] for r in simulation_results]
            max_drawdowns = [r['max_drawdown'] for r in simulation_results
                             if r['max_drawdown'] is not None]
            sharpe_ratios = [r['sharpe_ratio'] for r in simulation_results]
            benchmark_return = self._benchmark_return(
                ai_signals, historical_data, config)
            monte_carlo_results = {
                'available': True,
                'simulations_count': len(simulation_results),
                'failed_simulations': len(_failed_sims),
                'benchmark_symbol': getattr(config, 'benchmark_symbol', '000300'),
                'benchmark_return': benchmark_return,
                'benchmark_excluded_from_simulation': True,
                'costs_included': True,
                'noise_model': 'block_constant_per_symbol',
                'noise_block_bars': _block,
                'budget_cells': _budget_cells,
                'terminal_liquidation_costs_included': True,
                'mean_terminal_liquidation_cost': float(np.mean([
                    r.get('terminal_liquidation_cost', 0.0)
                    for r in simulation_results])) if simulation_results
                else 0.0,
                'return_statistics': {
                    'mean': float(np.mean(returns)),
                    'std': float(np.std(returns)),
                    'min': float(np.min(returns)),
                    'max': float(np.max(returns)),
                    'percentile_5': float(np.percentile(returns, 5)),
                    'percentile_95': float(np.percentile(returns, 95))
                },
                'drawdown_statistics': {
                    'mean': float(np.mean(max_drawdowns))
                    if max_drawdowns else None,
                    'std': float(np.std(max_drawdowns))
                    if max_drawdowns else None,
                    'max': float(np.max(max_drawdowns))
                    if max_drawdowns else None
                },
                'sharpe_statistics': {
                    'mean': float(np.mean(sharpe_ratios)),
                    'std': float(np.std(sharpe_ratios)),
                    'min': float(np.min(sharpe_ratios)),
                    'max': float(np.max(sharpe_ratios))
                },
                'probability_of_loss': len(
                    [r for r in returns if r < 0]) / len(returns),
                # 对基准收益的超越概率; 无基准数据为 None 不编造
                'probability_of_outperformance': (
                    len([r for r in returns if r > benchmark_return])
                    / len(returns)
                    if benchmark_return is not None else None),
            }
            logger.info("蒙特卡洛模拟完成")
            return monte_carlo_results
        except Exception as e:
            logger.error(f"蒙特卡洛模拟失败: {e}")
            return {'available': False, 'simulations_count': 0, 'error': str(e)}

    def _run_simplified_backtest(self,
                               ai_signals: pd.DataFrame,
                               historical_data: pd.DataFrame,
                               config: AISelectionBacktestConfig) -> Dict[str, Any]:
        """简化回测（蒙特卡洛用）: 剔基准股, 全 CostModel 成本,
        期末强平按卖出滑点+佣金(最低)+印花+过户补全。"""
        try:
            from core.cost_model import CostModel as _CM, lot_for_code as _lot
            _cm = _CM(commission_pct=config.commission_pct,
                      min_commission=getattr(config, 'min_commission', 5.0),
                      slippage_pct=getattr(config, 'slippage_pct', 0.001))
            capital = config.initial_capital
            positions = {}
            trades = 0
            daily_portfolio_values = {}
            # 价格/信号有限正门:中间日NaN close毒化drawdown=nan/sharpe=0
            # 不得计成功模拟;坏价整场标available=False/degraded
            import math as _m6
            _cap6 = config.initial_capital
            if isinstance(_cap6, bool) or not isinstance(_cap6, (int, float)) \
                    or not _m6.isfinite(_cap6) or _cap6 <= 0:
                return {'available': False, 'degraded': True,
                        'error': f'initial_capital非法: {_cap6!r}',
                        'total_return': None, 'max_drawdown': None,
                        'sharpe_ratio': None, 'total_trades': 0,
                        'final_capital': None, 'costs_included': False}
            for _col6 in ('close', 'ai_signal'):
                if _col6 not in ai_signals.columns:
                    return {'available': False, 'degraded': True,
                            'error': f'缺{_col6}列', 'total_return': None,
                            'max_drawdown': None, 'sharpe_ratio': None,
                            'total_trades': 0, 'final_capital': None,
                            'costs_included': False}
                _s6 = ai_signals[_col6]
                if str(_s6.dtype) == 'bool' or _s6.map(lambda v: isinstance(v, bool)).any():
                    return {'available': False, 'degraded': True,
                            'error': f'{_col6}含bool', 'total_return': None,
                            'max_drawdown': None, 'sharpe_ratio': None,
                            'total_trades': 0, 'final_capital': None,
                            'costs_included': False}
                _v6 = pd.to_numeric(_s6, errors='coerce')
                _bad6 = ~np.isfinite(_v6.values.astype(float))
                if _col6 == 'close':
                    _bad6 = _bad6 | (_v6.values.astype(float) <= 0)
                if _bad6.any():
                    return {'available': False, 'degraded': True,
                            'error': f'{_col6}含NaN/Inf/非正价{int(_bad6.sum())}行',
                            'total_return': None, 'max_drawdown': None,
                            'sharpe_ratio': None, 'total_trades': 0,
                            'final_capital': None, 'costs_included': False}
            _sig = ai_signals[
                ai_signals['symbol'] != getattr(config, 'benchmark_symbol', '000300')].copy()
            _sig = _sig.sort_values(['symbol', 'date'])
            _sig['ai_signal'] = _sig.groupby('symbol')['ai_signal'].shift(1).fillna(0)  # causal next-bar
            last_prices = {}
            for date, day_data in _sig.groupby('date'):
                _rows = day_data.to_dict('records')
                for row_dict in _rows:
                    last_prices[row_dict['symbol']] = row_dict['close']
                # Pass 1: sells (frees capital). Pass 2: buys split
                # the available budget EQUALLY across buy intents.
                # The old sequential loop gave early symbols (row
                # order) capital*position_size each and starved later
                # ones: allocation depended on sort order, not signal.
                for row_dict in _rows:
                    if row_dict['ai_signal'] < 0 and row_dict['close'] > 0:
                        held = positions.pop(row_dict['symbol'], 0)
                        if held > 0:
                            _exec = row_dict['close'] * (1 - _cm.slippage_pct)
                            capital += held * _exec - _cm.fees(
                                held * _exec, is_sell=True, trade_date=date).total
                            trades += 1
                _buy_rows = [r for r in _rows
                             if r['ai_signal'] > 0 and r['close'] > 0
                             and r['symbol'] not in positions]
                if _buy_rows and capital > 0:
                    _budget_total = capital * min(
                        1.0, config.position_size * len(_buy_rows))
                    _per_name = _budget_total / len(_buy_rows)
                    for row_dict in sorted(_buy_rows,
                                           key=lambda r: str(r['symbol'])):
                        price = row_dict['close']
                        _ls, _lst = _lot(row_dict['symbol'])
                        _exec = price * (1 + _cm.slippage_pct)
                        shares = int(_CM(lot_size=_ls, lot_step=_lst)
                                     .round_down_lot(
                                         _cm.affordable_shares(
                                             min(_per_name, capital), price)))
                        if shares > 0:
                            cost = shares * _exec + _cm.fees(
                                shares * _exec, is_sell=False).total
                            if capital >= cost:
                                capital -= cost
                                positions[row_dict['symbol']] = shares
                                trades += 1
                day_total_value = capital + sum(
                    held_shares * last_prices[symbol]
                    for symbol, held_shares in positions.items()
                    if symbol in last_prices)
                daily_portfolio_values[date] = day_total_value
            # 期末强平补全成本: 卖出滑点 + 佣金(含最低) + 印花 + 过户
            # (旧实现只扣 commission_pct 一项, 系统性高估期末权益)
            final_value = capital
            terminal_cost = 0.0
            _terminal_date = (max(daily_portfolio_values)
                              if daily_portfolio_values else None)
            for symbol, shares in positions.items():
                last_price = last_prices.get(symbol)
                if last_price is None or last_price <= 0:
                    continue
                _exec = last_price * (1 - _cm.slippage_pct)
                fees = _cm.fees(shares * _exec, is_sell=True,
                                trade_date=_terminal_date)
                proceeds = shares * _exec - fees.total
                terminal_cost += (shares * last_price - proceeds)
                final_value += proceeds
                trades += 1
            if daily_portfolio_values:
                _last_date = sorted(daily_portfolio_values.keys())[-1]
                daily_portfolio_values[_last_date] = final_value
            total_return = (final_value - config.initial_capital) / \
                config.initial_capital
            sorted_dates = sorted(daily_portfolio_values.keys())
            if len(sorted_dates) > 1:
                portfolio_values = np.array(
                    [daily_portfolio_values[d] for d in sorted_dates],
                    dtype=float)
                daily_returns = np.diff(portfolio_values) / \
                    portfolio_values[:-1]
                volatility = float(np.std(daily_returns) * np.sqrt(252))
                cumulative = np.cumprod(1 + daily_returns)
                running_max = np.maximum.accumulate(cumulative)
                drawdowns = (cumulative - running_max) / running_max
                max_drawdown = float(-np.min(drawdowns))
            else:
                volatility = None
                max_drawdown = None
                daily_returns = np.array([])
            if volatility is not None and volatility > 0:
                risk_free_rate = 0.02
                annual_mean = np.mean(daily_returns) * 252
                sharpe_ratio = (annual_mean - risk_free_rate) / volatility
            else:
                sharpe_ratio = 0.0
            # 终值/指标有限门:毒化结果不计成功
            if not all(np.isfinite([total_return, final_value, sharpe_ratio])) \
                    or (max_drawdown is not None and not np.isfinite(max_drawdown)):
                return {'available': False, 'degraded': True,
                        'error': 'simplified_backtest_nonfinite_metrics',
                        'total_return': None, 'max_drawdown': None,
                        'sharpe_ratio': None, 'total_trades': trades,
                        'final_capital': None, 'costs_included': False}
            return {
                'available': True, 'degraded': False,
                'total_return': float(total_return),
                'max_drawdown': max_drawdown,
                'sharpe_ratio': float(sharpe_ratio),
                'total_trades': trades,
                'final_capital': float(final_value),
                'terminal_liquidation_cost': float(terminal_cost),
                'costs_included': True,
                '_approx': 'simplified MC: no limit/suspension gating; '
                           'benchmark excluded; terminal liquidation '
                           'full costs',
            }
        except Exception as e:
            logger.error(f"简化回测失败: {e}")
            # 失败路径不得以零收益计入Monte Carlo统计
            return {'available': False, 'error': str(e),
                    'total_return': None, 'max_drawdown': None,
                    'sharpe_ratio': None, 'total_trades': 0,
                    'final_capital': None, 'costs_included': False}

    def _run_stress_test(self,
                       backtest_result: pd.DataFrame,
                       historical_data: pd.DataFrame) -> Dict[str, Any]:
        """运行压力测试"""
        try:
            logger.info("开始压力测试")
            
            stress_results = {}
            
            # 市场崩盘场景 (2008年金融危机)
            crash_scenario = self._simulate_market_crash(backtest_result)
            stress_results['market_crash_scenario'] = crash_scenario
            
            # 高波动率场景
            volatility_scenario = self._simulate_high_volatility(backtest_result)
            stress_results['high_volatility_scenario'] = volatility_scenario
            
            # 流动性枯竭场景
            liquidity_scenario = self._simulate_liquidity_crisis(backtest_result)
            stress_results['liquidity_crisis_scenario'] = liquidity_scenario
            
            # 系统性风险场景
            systemic_risk_scenario = self._simulate_systemic_risk(backtest_result)
            stress_results['systemic_risk_scenario'] = systemic_risk_scenario
            
            _unavail = [k for k, v in stress_results.items()
                        if not (isinstance(v, dict) and v.get('available'))]
            stress_results['available'] = not _unavail
            stress_results['degraded'] = bool(_unavail)
            if _unavail:
                stress_results['unavailable_scenarios'] = _unavail
                logger.warning(f"压力测试场景未实现/不可用: {_unavail}")
            else:
                logger.info("压力测试完成")
            return stress_results

        except Exception as e:
            logger.error(f"压力测试失败: {e}")
            return {'available': False, 'degraded': True, 'error': str(e)}
    
    def _simulate_market_crash(self, backtest_result: pd.DataFrame) -> Dict[str, Any]:
        try:
            logger.warning("市场崩盘模拟依赖真实压力测试引擎，当前无法执行真实模拟。返回空结果。")
            return {'available': False, 'reason': 'not_implemented'}
        except Exception as e:
            logger.error(f"市场崩盘模拟失败: {e}")
            return {'available': False, 'error': str(e)}
    
    def _simulate_high_volatility(self, backtest_result: pd.DataFrame) -> Dict[str, Any]:
        """模拟高波动率场景"""
        try:
            logger.warning("高波动率模拟依赖真实压力测试引擎，当前无法执行真实模拟。返回空结果。")
            return {'available': False, 'reason': 'not_implemented'}
        except Exception as e:
            logger.error(f"高波动率模拟失败: {e}")
            return {'available': False, 'error': str(e)}
    
    def _simulate_liquidity_crisis(self, backtest_result: pd.DataFrame) -> Dict[str, Any]:
        try:
            logger.warning("流动性危机模拟依赖真实压力测试引擎，当前无法执行真实模拟。返回空结果。")
            return {'available': False, 'reason': 'not_implemented'}
        except Exception as e:
            logger.error(f"流动性危机模拟失败: {e}")
            return {'available': False, 'error': str(e)}
    
    def _simulate_systemic_risk(self, backtest_result: pd.DataFrame) -> Dict[str, Any]:
        try:
            logger.warning("系统性风险模拟依赖真实压力测试引擎，当前无法执行真实模拟。返回空结果。")
            return {'available': False, 'reason': 'not_implemented'}
        except Exception as e:
            logger.error(f"系统性风险模拟失败: {e}")
            return {'available': False, 'error': str(e)}

    def _calculate_factor_attribution(self,
                                    backtest_result: pd.DataFrame,
                                    ai_signals: pd.DataFrame) -> Dict[str, Any]:
        """因子归因: only with a real benchmark/market return series.

        Q6: the old code set market contribution = mean(returns)*n =
        total return, so specific_return was identically 0 -- a fake
        attribution. Without benchmark returns there is nothing to
        attribute against; say so instead of fabricating. With a
        benchmark column, beta is OLS-estimated and
        specific = total - beta*sum(benchmark)."""
        try:
            if backtest_result is None or backtest_result.empty or 'returns' not in backtest_result.columns:
                logger.warning("无法计算因子归因，回测结果数据不足")
                return {'available': False, 'reason': 'no_returns'}
            bench_col = next((c for c in ('benchmark_returns',
                                          'market_returns',
                                          'benchmark_return')
                              if c in backtest_result.columns), None)
            if bench_col is None:
                return {'available': False,
                        'reason': 'no_benchmark_returns',
                        'note': '无基准收益序列, 不编造市场/特异归因'}
            _raw = backtest_result[['returns', bench_col]].apply(
                pd.to_numeric, errors='coerce')
            if not np.isfinite(_raw.dropna().values).all():
                return {'available': False, 'reason': 'nonfinite_returns'}
            df = _raw.dropna()
            if len(df) < 5:
                return {'available': False, 'reason': 'too_few_points'}
            if (df['returns'] < -1).any() or (df[bench_col] < -1).any():
                return {'available': False, 'reason': 'return_below_minus_one'}
            r = df['returns'].astype(float).values
            m = df[bench_col].astype(float).values
            var_m = float(np.var(m, ddof=1))
            if var_m <= 0:
                return {'available': False, 'reason': 'benchmark_flat'}
            beta = float(np.cov(r, m, ddof=1)[0, 1] / var_m)
            alpha_daily = float(np.mean(r) - beta * np.mean(m))
            total_return = float(np.sum(r))
            market_contrib = beta * float(np.sum(m))
            specific = total_return - market_contrib
            return {
                'available': True,
                'benchmark_column': bench_col,
                'market': {
                    'exposure': beta,
                    'factor_return': float(np.sum(m)),
                    'contribution': market_contrib,
                    'contribution_pct': (market_contrib / total_return
                                         if total_return != 0 else None),
                },
                'alpha_daily': alpha_daily,
                'total_factor_contribution': market_contrib,
                'specific_return': specific,
                'total_return': total_return,
            }
        except Exception as e:
            logger.error(f"因子归因分析失败: {e}")
            return {'available': False, 'reason': str(e)}

    def _calculate_selection_accuracy(self, ai_signals: pd.DataFrame) -> Dict[str, Any]:
        """选股准确性 from REALISED next-bar returns (Q5).

        The old 'accuracy' was the share of high-confidence signals --
        confidence grading itself, with zero outcome data. Now a signal
        is correct iff the next bar (same symbol) moves its way:
        +1 & fwd>0, or -1 & fwd<0. Last bar per symbol is unevaluable
        and excluded (counted in n_unevaluated)."""
        try:
            out: Dict[str, Any] = {'method': 't_plus_1_to_t_plus_2_realised'}
            if ai_signals is None or ai_signals.empty or \
                    'ai_signal' not in ai_signals.columns:
                return {**out, 'available': False, 'total_signals': 0}
            sig = ai_signals.copy()
            _sig_vals = pd.to_numeric(sig['ai_signal'], errors='coerce')
            _sig_ok = _sig_vals.isin([-1, 0, 1]) & (sig['ai_signal'].dtype != bool)
            out['invalid_signal_count'] = int((~_sig_ok).sum())
            if out['invalid_signal_count']:
                out['degraded'] = True
            sig = sig[_sig_ok].copy()
            sig['ai_signal'] = _sig_vals[_sig_ok].astype(int)
            out['total_signals'] = int((sig['ai_signal'] != 0).sum())
            out['positive_signals'] = int((sig['ai_signal'] > 0).sum())
            out['negative_signals'] = int((sig['ai_signal'] < 0).sum())
            if 'close' not in sig.columns:
                logger.warning("无close列, 无法计算真实后验准确率")
                return {**out, 'available': False,
                        'reason': 'no_close_for_realised_return'}
            # R6: engine executes at t+1 close, so the tradable return
            # is t+1 -> t+2, not signal-day -> t+1.
            if 'symbol' in sig.columns and 'date' in sig.columns:
                sig = sig.sort_values(['symbol', 'date'], kind='mergesort')
                _g = sig.groupby('symbol', sort=False)['close']
                nxt, base = _g.shift(-2), _g.shift(-1)
            elif 'date' in sig.columns:
                sig = sig.sort_values('date', kind='mergesort')
                nxt, base = sig['close'].shift(-2), sig['close'].shift(-1)
            else:
                nxt, base = sig['close'].shift(-2), sig['close'].shift(-1)
            _close = pd.to_numeric(sig['close'], errors='coerce')
            _price_ok = _close.notna() & np.isfinite(_close.astype(float)) & (_close > 0)
            out['invalid_price_count'] = int((~_price_ok).sum())
            if out['invalid_price_count']:
                out['degraded'] = True
            _nxt = pd.to_numeric(nxt, errors='coerce')
            _base = pd.to_numeric(base, errors='coerce')
            _fwd_ok = (_nxt > 0) & (_base > 0) & np.isfinite(_nxt.astype(float)) \
                & np.isfinite(_base.astype(float))
            fwd = (_nxt / _base - 1.0).where(_fwd_ok)
            ev = sig[(sig['ai_signal'] != 0) & fwd.notna()]
            fwd_ev = fwd.loc[ev.index]
            out['n_evaluated'] = int(len(ev))
            out['n_unevaluated'] = int(out['total_signals'] - len(ev))
            if len(ev) == 0:
                return {**out, 'available': False,
                        'reason': 'no_evaluable_signals'}
            hit = ((ev['ai_signal'] > 0) & (fwd_ev > 0)) | \
                  ((ev['ai_signal'] < 0) & (fwd_ev < 0))
            tp = int(((ev['ai_signal'] > 0) & (fwd_ev > 0)).sum())
            pred_pos = int((ev['ai_signal'] > 0).sum())
            actual_up = int((fwd_ev > 0).sum())
            precision = tp / pred_pos if pred_pos else 0.0
            recall = tp / actual_up if actual_up else 0.0
            out.update({
                'available': True,
                'signal_accuracy': float(hit.mean()),
                'precision': float(precision),
                'recall': float(recall),
                'f1_score': float(2 * precision * recall
                                  / (precision + recall))
                if (precision + recall) > 0 else 0.0,
                'avg_fwd_return_positive': float(
                    fwd_ev[ev['ai_signal'] > 0].mean())
                if pred_pos else None,
                'avg_fwd_return_negative': float(
                    fwd_ev[ev['ai_signal'] < 0].mean())
                if (ev['ai_signal'] < 0).any() else None,
            })
            return out
        except Exception as e:
            logger.error(f"计算选股准确性失败: {e}")
            return {'available': False, 'reason': str(e)}

    def _calculate_recommendation_quality(self, ai_signals: pd.DataFrame) -> Dict[str, Any]:
        """推荐质量:高置信比率分子限活跃信号(比率∈[0,1]),坏点披露。"""
        try:
            if ai_signals is None or len(ai_signals) == 0:
                return {'available': False, 'degraded': True, 'reason': 'no_signals'}
            valid, invalid = self._signal_domain_stats(
                ai_signals, cols=('ai_signal', 'confidence'))
            _svalid, _sinvalid = self._signal_domain_stats(
                ai_signals, cols=('signal_strength',))
            invalid.update(_sinvalid)
            sig = ai_signals[valid]
            _ssig = ai_signals[_svalid]
            out = {'available': bool(len(sig)),
                   'degraded': bool(any(invalid.values())),
                   'invalid_counts': invalid,
                   'valid_signals': int(len(sig))}
            if not len(sig):
                out['reason'] = 'all_signals_invalid'
                return out
            active = sig[sig['ai_signal'] != 0]
            out['active_signals'] = int(len(active))
            out['high_confidence_ratio'] = (
                float((active['confidence'] > 0.8).mean()) if len(active) else None)
            out['avg_signal_strength'] = float(_ssig['signal_strength'].mean()) if len(_ssig) else None
            out['signal_strength_variance'] = (
                float(_ssig['signal_strength'].var()) if len(_ssig) > 1
                else (0.0 if len(_ssig) else None))
            if 'date' in sig.columns:
                daily = (sig['ai_signal'] != 0).groupby(sig['date']).sum()
                out['avg_daily_signals'] = float(daily.mean()) if len(daily) else None
                out['signal_consistency'] = (
                    float(1 - daily.std() / daily.mean())
                    if len(daily) > 1 and daily.mean() > 0 else None)
            else:
                out['avg_daily_signals'] = None
                out['signal_consistency'] = None
            return out
        except Exception as e:
            logger.error(f"计算推荐质量失败: {e}")
            return {'available': False, 'degraded': True, 'reason': str(e)}

    @staticmethod
    def _monthly_returns(df):
        try:
            if df is None or 'returns' not in df or not len(df):
                return []
            _s = pd.to_numeric(df['returns'], errors='coerce')
            if not np.isfinite(_s.dropna().values).all() or (_s < -1).any():
                return []
            _idx = pd.to_datetime(df.index, errors='coerce')
            if _idx.isna().all():
                return []
            _s.index = _idx
            _m = _s.dropna().groupby(_s.dropna().index.to_period('M')).apply(lambda x: float((1 + x).prod() - 1))
            return [{'month': str(k), 'return': float(v)} for k, v in _m.items()]
        except Exception as e:
            logger.error(f"月收益计算失败(空结果非无数据): {e}")
            return []

    @staticmethod
    def _json_safe(value, _depth=0):
        """JSON 严格化:numpy/Decimal/Enum/日期归一,NaN/Inf/未知对象抛错
        (不靠 default=str 把坏值洗成字符串落库)。"""
        import math as _m
        if _depth > 30:
            raise ValueError('json nesting too deep')
        if value is None or isinstance(value, (bool, str, int)):
            return value
        if isinstance(value, float):
            if not _m.isfinite(value):
                raise ValueError('nonfinite float in json payload')
            return value
        if isinstance(value, dict):
            return {str(k): AISelectionBacktestService._json_safe(v, _depth + 1)
                    for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [AISelectionBacktestService._json_safe(v, _depth + 1) for v in value]
        if isinstance(value, (set, frozenset)):
            return [AISelectionBacktestService._json_safe(v, _depth + 1)
                    for v in sorted(value, key=str)]
        if type(value).__module__.startswith('numpy'):
            return AISelectionBacktestService._json_safe(value.item(), _depth + 1)
        if isinstance(value, Enum):
            return AISelectionBacktestService._json_safe(value.value, _depth + 1)
        from decimal import Decimal as _Dec
        if isinstance(value, _Dec):
            if not value.is_finite():
                raise ValueError('nonfinite Decimal')
            return float(value)
        from datetime import date as _date_js
        if isinstance(value, _date_js):
            return value.isoformat()
        raise ValueError(f'not json serializable: {type(value).__name__}')

    def _save_backtest_result(self, user_id: str, result: AISelectionBacktestResult) -> bool:
        """保存回测结果:空 user/非有限指标/NaN JSON 整批拒绝不落库,
        回执 strict("false"/{success:False} 不算成功,正 id 算成功)。"""
        import math as _m
        try:
            if not isinstance(user_id, str) or not user_id.strip():
                logger.warning("user_id 为空拒绝落库")
                return False
            if not self.database_service:
                logger.warning("数据库服务不可用，跳过结果保存")
                return False
            _metrics = result.unified_risk_metrics
            _num_fields = ('total_return', 'annualized_return', 'volatility',
                           'sharpe_ratio', 'max_drawdown', 'win_rate',
                           'profit_factor', 'calmar_ratio', 'sortino_ratio',
                           'beta', 'alpha', 'information_ratio',
                           'tracking_error', 'benchmark_return',
                           'excess_return', 'turnover_rate')
            _vals = {}
            for _f in _num_fields:
                _v = getattr(_metrics, _f, None)
                if _v is not None and (isinstance(_v, bool)
                                       or not isinstance(_v, (int, float))
                                       or not _m.isfinite(float(_v))):
                    logger.warning(f"指标 {_f} 非有限拒绝落库: {_v!r}")
                    return False
                _vals[_f] = None if _v is None else float(_v)
            if isinstance(result.execution_time, bool) \
                    or not isinstance(result.execution_time, (int, float)) \
                    or not _m.isfinite(float(result.execution_time)) \
                    or float(result.execution_time) < 0:
                return False
            if isinstance(result.total_simulations, bool) \
                    or not isinstance(result.total_simulations, int) \
                    or result.total_simulations < 0:
                return False
            if not isinstance(result.calculation_timestamp, datetime):
                return False
            _cfg = self._json_safe(
                {k: v for k, v in vars(result.backtest_config).items()})
            _returns = []
            if result.backtest_result is not None \
                    and 'returns' in getattr(result.backtest_result, 'columns', []):
                _returns = result.backtest_result['returns'].tolist()
            _returns = self._json_safe(_returns)  # NaN 在此抛错整批拒绝
            def _dump(v):
                return json.dumps(self._json_safe(v), ensure_ascii=False,
                                  allow_nan=False)
            backtest_data = {
                'user_id': user_id.strip(),
                'backtest_config': _dump(_cfg),
                **_vals,
                'backtest_data': _dump({'config': _cfg, 'universe_metadata':
                                        getattr(result, 'universe_metadata', None)}),
                'daily_returns': _dump(_returns),
                'monthly_returns': _dump(self._monthly_returns(result.backtest_result)),
                'trade_records': _dump((result.ai_selection_metrics or {}).get('trade_records') or []),
                'ai_selection_metrics': _dump(result.ai_selection_metrics or {}),
                'personalization_impact': _dump(result.personalization_impact or {}),
                'monte_carlo_results': _dump(result.monte_carlo_results or {}),
                'stress_test_results': _dump(result.stress_test_results or {}),
                'factor_attribution': _dump(result.factor_attribution or {}),
                'calculation_timestamp': result.calculation_timestamp.isoformat(),
                'execution_time': float(result.execution_time),
                'total_simulations': result.total_simulations
            }
            receipt = self.database_service.save_backtest_result(backtest_data)
            from core.bool_parsing import receipt_ok as _receipt_ok
            _ok = _receipt_ok(receipt)
            if not _ok:
                # 落库 id 形态:正整数/非失败字符串 id 亦为成功回执
                if isinstance(receipt, int) and not isinstance(receipt, bool) and receipt > 0:
                    _ok = True
                elif isinstance(receipt, str) and receipt.strip() \
                        and receipt.strip().lower() not in (
                            'false', '0', 'error', 'failed', 'fail', 'none', 'null'):
                    _ok = True
                elif isinstance(receipt, dict) and receipt.get('id') is not None \
                        and not receipt.get('error'):
                    _ok = _receipt_ok({'success': True}) and str(receipt['id']).strip() not in ('', '0', 'false')
            if _ok:
                logger.info(f"回测结果保存成功，ID: {receipt}")
                return True
            logger.warning(f"回测结果保存回执非成功: {receipt!r}")
            return False
        except Exception as e:
            logger.error(f"保存回测结果失败: {e}")
            return False

    def generate_backtest_report(self,
                               result: AISelectionBacktestResult,
                               report_type: BacktestReportType = BacktestReportType.PROFESSIONAL) -> str:
        """
        生成回测报告
        
        Args:
            result: 回测结果
            report_type: 报告类型
            
        Returns:
            格式化的报告字符串
        """
        try:
            def _f(v, fmt):
                return format(v, fmt) if isinstance(v,(int,float)) and not isinstance(v,bool) and v==v and abs(v)!=float('inf') else '未评估'
            timestamp = result.calculation_timestamp.strftime('%Y-%m-%d %H:%M:%S')
            
            # 基础信息
            report = f"""
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
AI选股策略回测报告
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

📋 基本信息
   报告生成时间: {timestamp}
   回测级别: {result.backtest_config.backtest_level.value}
   初始资金: {result.backtest_config.initial_capital:,.2f}
   回测周期: {getattr(result.backtest_config,'start_date',None) or (getattr(result,'universe_metadata',{}) or {}).get('backtest_start_date','未知')} 至 {getattr(result.backtest_config,'end_date',None) or (getattr(result,'universe_metadata',{}) or {}).get('backtest_end_date','未知')}
   执行时间: {result.execution_time:.2f}秒
"""
            
            # 幸存者偏差标注（硬编码池历史回测必须显式提示）
            _um = getattr(result, 'universe_metadata', {}) or {}
            if getattr(result, 'survivorship_bias_warning', False):
                report += f"""
⚠️ 幸存者偏差警告
   {_um.get('survivorship_bias_reason', '股票池非 PIT 历史成分')}
   股票池来源: {_um.get('pool_source', 'unknown')} | 成分: {_um.get('symbols', '见universe_metadata')}
   成分生效日: {_um.get('constituent_effective_date') or '未知（无PIT历史成分数据，未编造）'} | 池快照日: {_um.get('universe_snapshot_date', '未知')}
"""

            # 核心绩效指标
            metrics = result.unified_risk_metrics
            report += f"""
📈 核心绩效指标
   总收益率: {_f(metrics.total_return,'+.2%')}
   年化收益率: {_f(metrics.annualized_return,'+.2%')}
   波动率: {_f(metrics.volatility,'.2%')}
   夏普比率: {_f(metrics.sharpe_ratio,'.3f')}
   最大回撤: {_f(metrics.max_drawdown,'.2%')}
   卡玛比率: {_f(metrics.calmar_ratio,'.3f')}
   索提诺比率: {_f(metrics.sortino_ratio,'.3f')}
"""
            
            # 风险指标
            report += f"""
📉 风险指标
   VaR (95%): {_f(metrics.var_95,'.2%')}
   CVaR (95%): {_f(metrics.cvar_95,'.2%')}
   下行偏差: {_f(metrics.downside_deviation,'.2%')}
   尾部比率: {_f(getattr(metrics,'tail_ratio',None),'.3f')}
   偏度: {_f(getattr(metrics,'skewness',None),'.3f')}
   峰度: {_f(getattr(metrics,'kurtosis',None),'.3f')}
"""
            
            # 交易统计
            report += f"""
交易统计
   总交易次数: {getattr(metrics, 'total_trades', 0)}次
   胜率: {_f(metrics.win_rate,'.1%')}
   盈亏比: {_f(metrics.profit_factor,'.2f')}:1
   恢复因子: {_f(getattr(metrics,'recovery_factor',None),'.3f')}
"""
            
            # 相对指标
            report += f"""
相对指标
   Beta系数: {_f(getattr(metrics,'beta',None),'.3f')}
   Alpha收益: {_f(getattr(metrics,'alpha',None),'+.2%')}
   信息比率: {_f(getattr(metrics,'information_ratio',None),'.3f')}
   跟踪误差: {_f(getattr(metrics,'tracking_error',None),'.2%')}
   超额收益: {_f(getattr(metrics,'excess_return',None),'+.2%')}
"""
            
            # AI选股特有指标
            if result.ai_selection_metrics:
                ai_metrics = result.ai_selection_metrics
                report += f"""
🤖 AI选股指标
   信号密度: {_f(ai_metrics.get('signal_density'),'.2%')}
   平均置信度: {_f(ai_metrics.get('avg_confidence'),'.3f')}
   高置信度信号: {ai_metrics.get('high_confidence_signals', '未评估')}个
   平均信号强度: {_f(ai_metrics.get('avg_signal_strength'),'.3f')}
   选股多样性: {_f(ai_metrics.get('selection_diversity'),'.3f')}
"""
            
            # 个性化影响
            if result.personalization_impact:
                pers_impact = result.personalization_impact
                report += f"""
👤 个性化影响
   用户经验水平: {pers_impact.get('user_experience_level', 'N/A')}
   风险承受能力: {pers_impact.get('risk_tolerance_score', 0):.1f}
   投资风格: {pers_impact.get('investment_style', 'N/A')}
   个性化收益调整: {'未实测(需A/B回测)' if pers_impact.get('personalization_bonus') is None else format(pers_impact['personalization_bonus'], '+.2%')}
"""
            
            # 选股准确性
            if result.selection_accuracy and result.selection_accuracy.get('available') is False:
                report += f"\n选股准确性: 不可算({result.selection_accuracy.get('reason') or result.selection_accuracy.get('error') or 'unavailable'})\n"
            elif result.selection_accuracy:
                accuracy = result.selection_accuracy
                report += f"""
选股准确性
   总信号数: {accuracy.get('total_signals', 0)}个
   信号准确率: {accuracy.get('signal_accuracy', 0):.1%}
   精确率: {accuracy.get('precision', 0):.1%}
   召回率: {accuracy.get('recall', 0):.1%}
   F1得分: {accuracy.get('f1_score', 0):.3f}
"""
            
            # 推荐质量
            if result.recommendation_quality:
                quality = result.recommendation_quality
                report += f"""
⭐ 推荐质量
   高置信度比例: {_f(quality.get('high_confidence_ratio'),'.1%')}
   平均信号强度: {_f(quality.get('avg_signal_strength'),'.3f')}
   信号一致性: {_f(quality.get('signal_consistency'),'.3f')}
   日均信号数: {_f(quality.get('avg_daily_signals'),'.1f')}
"""
            
            # 蒙特卡洛结果
            if result.monte_carlo_results and result.monte_carlo_results.get('available') is False:
                report += f"\n蒙特卡洛模拟: 不可算({result.monte_carlo_results.get('reason') or result.monte_carlo_results.get('error') or 'unavailable'})\n"
            elif result.monte_carlo_results:
                mc_results = result.monte_carlo_results
                _prob_out = mc_results.get('probability_of_outperformance')
                _prob_out_txt = (f"{_prob_out:.1%}" if _prob_out is not None
                                 else "不可算(无基准数据)")
                _bench_ret = mc_results.get('benchmark_return')
                _bench_txt = (f"{_bench_ret:+.2%}" if _bench_ret is not None
                              else "无数据")
                report += f"""
蒙特卡洛模拟 ({mc_results.get('simulations_count', 0)}次)
   收益均值: {mc_results.get('return_statistics', {}).get('mean', 0):+.2%}
   收益标准差: {mc_results.get('return_statistics', {}).get('std', 0):.2%}
   5%分位数: {mc_results.get('return_statistics', {}).get('percentile_5', 0):+.2%}
   95%分位数: {mc_results.get('return_statistics', {}).get('percentile_95', 0):+.2%}
   亏损概率: {mc_results.get('probability_of_loss', 0):.1%}
   基准收益: {_bench_txt}
   超越基准概率: {_prob_out_txt}
"""
            
            # 压力测试结果
            if result.stress_test_results:
                stress_results = result.stress_test_results
                report += "\n⚡ 压力测试结果\n"
                _unavail = stress_results.get('unavailable_scenarios') or [
                    k for k, v in stress_results.items()
                    if isinstance(v, dict) and v.get('available') is False]
                for _sc in _unavail:
                    _sd = stress_results.get(_sc) or {}
                    report += (f"   {_sc}: 不可用/未评估"
                               f"({ _sd.get('reason') or _sd.get('error') or 'unavailable'})\n")
                if stress_results.get('available') is False and not _unavail:
                    report += "   压力测试整体不可用/未评估\n"
                for scenario_name, scenario_data in stress_results.items():
                    if isinstance(scenario_data, dict) and 'scenario_name' in scenario_data:
                        report += (f"   {scenario_data['scenario_name']}:\n"
                                   f"     收益影响: {_f(scenario_data.get('impact_on_return'),'+.2%')}\n"
                                   f"     调整后收益: {_f(scenario_data.get('adjusted_return'),'+.2%')}\n")
            
            # 因子归因
            if result.factor_attribution and result.factor_attribution.get('available') is False:
                report += f"\n因子归因分析: 不可算({result.factor_attribution.get('reason') or 'unavailable'})\n"
            elif result.factor_attribution:
                factor_attr = result.factor_attribution
                report += f"""
🔍 因子归因分析
   总因子贡献: {factor_attr.get('total_factor_contribution', 0):+.2%}
   特有收益: {factor_attr.get('specific_return', 0):+.2%}
"""
                
                for factor, data in factor_attr.items():
                    if isinstance(data, dict) and 'contribution' in data:
                        report += f"""
   {factor.title()}因子:
     暴露度: {data.get('exposure', 0):.3f}
     因子收益: {data.get('factor_return', 0):+.2%}
     贡献度: {data.get('contribution', 0):+.2%}
"""
            
            _am = result.ai_selection_metrics or {}
            from core.bool_parsing import strict_bool as _sb_rep
            if _sb_rep(_am.get('degraded')) or _am.get('persisted') is False or _am.get('sleeves_dropped'):
                report += f"\n⚠️ 降级/落库披露: degraded={_am.get('degraded')} reason={_am.get('degraded_reason')} persisted={_am.get('persisted')} sleeves_dropped={_am.get('sleeves_dropped')}\n"
            # 报告结尾
            report += f"""
报告生成完成 | 生成时间: {timestamp}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
            
            logger.info(f"回测报告生成完成，类型: {report_type.value}")
            return report
            
        except Exception as e:
            logger.error(f"生成回测报告失败: {e}")
            return f"报告生成失败: {str(e)}"
    
    def batch_backtest(self, *args, **kwargs):
        with self._batch_lock:
            return self._batch_backtest_impl(*args, **kwargs)

    def _batch_backtest_impl(self,
                      user_id: str,
                      criteria_list: List[StockSelectionCriteria],
                      strategy_list: List[SelectionStrategy],
                      start_date: datetime,
                      end_date: datetime,
                      personalized: bool = True,
                      max_workers: int = 4) -> List[AISelectionBacktestResult]:
        """
        批量回测
        
        Args:
            user_id: 用户ID
            criteria_list: 选股标准列表
            strategy_list: 策略列表
            start_date: 开始日期
            end_date: 结束日期
            personalized: 是否使用个性化
            max_workers: 最大并行数
            
        Returns:
            回测结果列表
        """
        results = []
        _failures = []
        # 入口校验:workers/组合上限,非法不进线程池假跑
        _batch_err = None
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) \
                or not (1 <= max_workers <= 16):
            _batch_err = f'max_workers须1..16: {max_workers!r}'
        elif not isinstance(criteria_list, (list, tuple)) \
                or not isinstance(strategy_list, (list, tuple)):
            _batch_err = 'criteria_list/strategy_list须list'
        elif len(criteria_list) * len(strategy_list) > 100:
            _batch_err = 'batch组合超100上限'
        elif not isinstance(user_id, str) or not user_id.strip():
            _batch_err = 'user_id须非空字符串'
        if _batch_err:
            self._last_batch_failures = [{'error': _batch_err}]
            self.last_batch_failures = [{'error': _batch_err}]
            self.last_batch_status = 'failed'
            logger.error(f"批量回测入口拒绝: {_batch_err}")
            return []
        self._last_batch_failures = _failures
        # 失败须可见: 公开属性+状态,partial 不得冒充 complete
        self.last_batch_failures = []
        self.last_batch_status = 'running'
        try:
            logger.info(f"开始批量回测 - 用户: {user_id}, 组合数: {len(criteria_list) * len(strategy_list)}")
            
            # 生成所有组合
            test_combinations = []
            for criteria in criteria_list:
                for strategy in strategy_list:
                    test_combinations.append((criteria, strategy))
            
            # 使用线程池并行执行
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                # 提交所有任务
                future_to_combination = {
                    executor.submit(
                        self.run_backtest,
                        user_id,
                        criteria,
                        strategy,
                        start_date,
                        end_date,
                        personalized
                    ): (criteria, strategy)
                    for criteria, strategy in test_combinations
                }
                
                # 收集结果
                for future in as_completed(future_to_combination):
                    combination = future_to_combination[future]
                    try:
                        result = future.result()
                        results.append(result)
                        logger.info(f"组合回测完成: {combination[1].value}")
                    except Exception as e:
                        logger.error(f"组合回测失败 {combination}: {e}")
                        _failures.append(
                            {'strategy': str(getattr(combination[1], 'value', combination[1])),
                             'error': str(e)})
            
            _failed = len(test_combinations) - len(results)
            self.last_batch_status = ('no_data' if not test_combinations
                                      else 'failed' if _failed == len(test_combinations)
                                      else 'partial' if _failed else 'completed')
            self.last_batch_failures = list(_failures)
            logger.info(f"批量回测完成 - 成功: {len(results)}, 失败: {_failed}")
            return results
            
        except Exception as e:
            logger.error(f"批量回测失败: {e}")
            _failures.append({'error': str(e)})
            self.last_batch_failures = list(_failures)
            self.last_batch_status = 'partial' if results else 'failed'
            return results
    
    def compare_backtest_results(self,
                               results: List[AISelectionBacktestResult],
                               comparison_metrics: List[str] = None) -> Dict[str, Any]:
        """
        比较多个回测结果
        
        Args:
            results: 回测结果列表
            comparison_metrics: 比较指标列表
            
        Returns:
            比较结果字典
        """
        try:
            if not results:
                return {}
            
            # 默认比较指标
            if comparison_metrics is None:
                comparison_metrics = [
                    'total_return', 'annualized_return', 'sharpe_ratio', 
                    'max_drawdown', 'win_rate', 'profit_factor'
                ]
            
            comparison = {}
            
            for metric in comparison_metrics:
                values = []
                for i, result in enumerate(results):
                    _v = getattr(result.unified_risk_metrics, metric, None)
                    values.append(float(_v) if isinstance(_v,(int,float)) and not isinstance(_v,bool) and _v==_v and abs(_v)!=float('inf') else None)  # 缺失/非有限不填0不污染
                _present = [(i, v) for i, v in enumerate(values) if v is not None]
                if not _present:
                    comparison[metric] = {'values': values, 'available': False,
                                          'best_index': None, 'worst_index': None,
                                          'mean': None, 'std': None, 'median': None}
                    continue
                _vals = [v for _, v in _present]
                _higher = metric in ['total_return', 'annualized_return', 'sharpe_ratio', 'win_rate', 'profit_factor']
                comparison[metric] = {
                    'values': values, 'available': True,
                    'best_index': max(_present, key=lambda x: x[1])[0] if _higher else min(_present, key=lambda x: x[1])[0],
                    'worst_index': min(_present, key=lambda x: x[1])[0] if _higher else max(_present, key=lambda x: x[1])[0],
                    'mean': float(np.mean(_vals)), 'std': float(np.std(_vals)),
                    'median': float(np.median(_vals)),
                    'missing_count': len(values) - len(_present)}
                continue
                
                if values:
                    comparison[metric] = {
                        'values': values,
                        'best_index': np.argmax(values) if metric in ['total_return', 'annualized_return', 'sharpe_ratio', 'win_rate', 'profit_factor'] else np.argmin(values),
                        'worst_index': np.argmin(values) if metric in ['total_return', 'annualized_return', 'sharpe_ratio', 'win_rate', 'profit_factor'] else np.argmax(values),
                        'mean': np.mean(values),
                        'std': np.std(values),
                        'median': np.median(values)
                    }
            
            # 排名分析
            rankings = {}
            for metric in comparison_metrics:
                if metric in comparison:
                    values = comparison[metric]['values']
                    rankings[metric] = sorted([i for i, v in enumerate(values) if v is not None], key=lambda i: values[i], reverse=(metric in ['total_return', 'annualized_return', 'sharpe_ratio', 'win_rate', 'profit_factor']))
            
            comparison['rankings'] = rankings
            
            logger.info("回测结果比较完成")
            return comparison
            
        except Exception as e:
            logger.error(f"比较回测结果失败: {e}")
            return {}
    
    def optimize_backtest_parameters(self,
                                   user_id: str,
                                   base_criteria: StockSelectionCriteria,
                                   strategy: SelectionStrategy,
                                   start_date: datetime,
                                   end_date: datetime,
                                   parameter_grid: Dict[str, List],
                                   optimization_metric: str = 'sharpe_ratio',
                                   cv_folds: int = 3) -> Dict[str, Any]:
        """
        优化回测参数
        
        Args:
            user_id: 用户ID
            base_criteria: 基础选股标准
            strategy: 选股策略
            start_date: 开始日期
            end_date: 结束日期
            parameter_grid: 参数网格
            optimization_metric: 优化指标
            cv_folds: 交叉验证折数
            
        Returns:
            优化结果
        """
        _minimize = {'max_drawdown','max_drawdown_duration','volatility','var_95','cvar_95','downside_deviation'}
        try:
            if isinstance(cv_folds,bool) or not isinstance(cv_folds,int) or cv_folds < 1:
                raise ValueError('cv_folds须正整数')
            _known = set(vars(AISelectionBacktestConfig()).keys())
            _unknown = [k for k in parameter_grid if k not in _known]
            if _unknown:
                raise ValueError(f'未知优化参数拒绝静默忽略: {_unknown}')
            logger.info(f"开始参数优化 - 指标: {optimization_metric}, 网格大小: {len(parameter_grid)}")
            
            # 生成参数组合
            from itertools import product
            
            param_names = list(parameter_grid.keys())
            param_values = list(parameter_grid.values())
            if len(param_names)>32 or any(not isinstance(v,(list,tuple)) or not v or len(v)>1000 for v in param_values):
                raise ValueError('参数网格维度/候选无效或超上限')
            _total=1
            for _v in param_values:
                _total*=len(_v)
                if _total>1000: raise ValueError('参数组合总数超1000上限,拒绝全物化')
            param_combinations = (dict(zip(param_names, combo)) for combo in product(*param_values))
            
            optimization_results = []
            _failed = []
            for params in param_combinations:
              try:
                    # 经构造校验重建,网格值不绕过值域/strict_bool
                    backtest_config = AISelectionBacktestConfig(**params)
                
                    # 运行回测
                    result = self.run_backtest(
                        user_id=user_id,
                        stock_selection_criteria=base_criteria,
                        selection_strategy=strategy,
                        start_date=start_date,
                        end_date=end_date,
                        personalized=True,
                        backtest_config=backtest_config
                    )
                
                    # 记录优化指标
                    optimization_value = getattr(result.unified_risk_metrics, optimization_metric, None)
                    optimization_results.append({
                        'parameters': params,
                        'optimization_value': optimization_value
                    })
            
              except Exception as _e:
                  _failed.append({'parameters': params, 'error': str(_e)})
                  logger.error(f'参数组合失败隔离: {params} {_e}')

            # 排序并返回最佳参数
            import math as _m
            _valid = [r for r in optimization_results if isinstance(r['optimization_value'],(int,float)) and not isinstance(r['optimization_value'],bool) and _m.isfinite(r['optimization_value'])]
            if not _valid:
                logger.error("参数优化全部缺优化指标,不填0选最优")
                return {'best_parameters': None, 'best_value': None,
                        'status': 'failed', 'degraded': True,
                        'successful_combinations': 0,
                        'all_results': optimization_results,
                        'optimization_metric': optimization_metric,
                        'total_combinations': _total,
                        'failed_combinations': len(_failed), 'failed': _failed,
                        'cv_folds_requested': cv_folds, 'cv_applied': False}
            _valid.sort(key=lambda x: x['optimization_value'], reverse=(optimization_metric not in _minimize))
            best_result = _valid[0]
            
            optimization_summary = {
                'status': 'partial' if _failed else 'completed',
                'degraded': bool(_failed),
                'successful_combinations': len(_valid),
                'best_parameters': best_result['parameters'],
                'best_value': best_result['optimization_value'],
                'all_results': optimization_results,
                'optimization_metric': optimization_metric,
                'total_combinations': _total,
                'failed_combinations': len(_failed), 'failed': _failed,
                'cv_folds_requested': cv_folds, 'cv_applied': False,
                'optimization_direction': 'minimize' if optimization_metric in _minimize else 'maximize'
            }
            
            logger.info(f"参数优化完成 - 最佳{optimization_metric}: {best_result['optimization_value']:.4f}")
            return optimization_summary
            
        except Exception as e:
            logger.error(f"参数优化失败: {e}")
            return {'best_parameters': None, 'best_value': None, 'error': str(e),
                    'status': 'failed', 'degraded': True,
                    'optimization_metric': optimization_metric}
    
    def clear_cache(self):
        """清除缓存"""
        try:
            with self._cache_lock:
                self._backtest_cache.clear()
                self._performance_cache.clear()
            logger.info("回测缓存清除完成")
        except Exception as e:
            logger.error(f"清除缓存失败: {e}")