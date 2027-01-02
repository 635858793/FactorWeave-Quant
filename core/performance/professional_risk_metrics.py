from loguru import logger
"""
专业风险指标计算模块
符合CFA/FRM等国际金融标准的风险管理算法实现

基于以下标准：
- CFA Institute Portfolio Management (2025 Curriculum)  
- GARP FRM Risk Management Handbook (2024)
- Basel III International Regulatory Framework
- Bloomberg/Reuters专业终端算法标准
"""

import numpy as np
import pandas as pd
import scipy.stats as stats
from typing import Dict, List, Optional, Union, Tuple
import warnings


class ProfessionalRiskMetrics:
    """
    专业风险指标计算器

    实现符合CFA/FRM标准的风险管理算法，包括：
    - 多时间周期VaR计算
    - 增强型盈利因子
    - 精确的Sharpe比率计算
    - 专业回撤分析
    - 条件VaR和边际VaR
    """

    # 标准参数配置
    TRADING_DAYS_PER_YEAR = 252
    RISK_FREE_RATE_DEFAULT = 0.02  # 2%年化无风险利率

    # 标准置信度级别
    CONFIDENCE_LEVELS = {
        '90%': 0.90,
        '95%': 0.95,
        '99%': 0.99,
        '99.9%': 0.999
    }

    # 标准时间周期（交易日）
    TIME_HORIZONS = {
        '1d': 1,
        '1w': 5,
        '2w': 10,
        '1m': 22,
        '3m': 66,
        '6m': 126,
        '1y': 252
    }

    def __init__(self, risk_free_rate: float = RISK_FREE_RATE_DEFAULT):
        """
        初始化专业风险指标计算器

        Parameters:
        -----------
        risk_free_rate : float
            年化无风险利率，默认2%
        """
        self.risk_free_rate = risk_free_rate
        self.validation_enabled = True

    def calculate_var_comprehensive(self,
                                    returns: pd.Series,
                                    confidence_levels: List[float] = None,
                                    time_horizons: List[int] = None,
                                    method: str = 'parametric',
                                    random_state: int = None) -> Dict[str, Dict]:
        """
        计算符合CFA/FRM标准的综合VaR

        Parameters:
        -----------
        returns : pd.Series
            日收益率序列
        confidence_levels : List[float], optional
            置信度水平，默认[0.95, 0.99]
        time_horizons : List[int], optional  
            时间周期（交易日），默认[1, 10, 22, 252]
        method : str
            计算方法 ['parametric', 'historical', 'monte_carlo']

        Returns:
        --------
        Dict[str, Dict]
            多维度VaR结果

        理论依据:
        --------
        基于CFA Level II Risk Management标准：
        - 时间缩放公式：VaR(T) = VaR(1) × √T
        - 置信度：95%对应z=-1.645，99%对应z=-2.326
        - 相对VaR vs 绝对VaR的区别
        """
        if confidence_levels is None:
            confidence_levels = [0.95, 0.99]
        if time_horizons is None:
            time_horizons = [1, 10, 22, 252]
        # iter224a:参数域校验——horizon=0 曾报 VaR=0 假零、空列表
        # 只回 metadata 冒充成功、confidence=1.5/horizon=-5 出 NaN、
        # bool 置信出 inf。非法一律 ValueError,重复项去重保序。
        confidence_levels = self._validate_confidence_levels(confidence_levels)
        time_horizons = self._validate_time_horizons(time_horizons)
        if random_state is not None and (
                isinstance(random_state, bool)
                or not isinstance(random_state, (int, np.integer))
                or not (0 <= int(random_state) < 2 ** 32)):
            raise ValueError(f"random_state须[0,2^32)整数: {random_state!r}")

        # 输入验证 + 非有限清洗(iter224a):有效样本<2 或非有限占比
        # >50% 抛错,不带成功 metadata;sample_size 报有效数。
        clean, dropped = self._clean_returns(returns)

        results = {}

        try:
            if method == 'parametric':
                results = self._calculate_parametric_var(clean, confidence_levels, time_horizons)
            elif method == 'historical':
                results = self._calculate_historical_var(clean, confidence_levels, time_horizons)
            elif method == 'monte_carlo':
                results = self._calculate_monte_carlo_var(clean, confidence_levels, time_horizons,
                                                          random_state=random_state)
            else:
                raise ValueError(f"不支持的VaR计算方法: {method}")

            if not results:
                raise ValueError("VaR无结果(数据不足),拒绝拼metadata冒充成功")
            for _k, _v in results.items():
                for _f in ('relative_var', 'absolute_var'):
                    if not np.isfinite(_v.get(_f, np.nan)):
                        raise ValueError(f"VaR结果非有限拒绝交付: {_k}.{_f}={_v.get(_f)!r}")

            # 添加计算元数据
            results['metadata'] = {
                'method': method,
                'sample_size': len(clean),
                'raw_sample_size': len(returns),
                'dropped_nonfinite': dropped,
                'degraded': dropped > 0,
                'assessed': True,
                'calculation_date': pd.Timestamp.now(),
                'risk_free_rate': self.risk_free_rate,
                'standards_compliance': 'CFA/FRM'
            }

            logger.info(f"VaR计算完成: 方法={method}, 样本数={len(clean)}")

        except Exception as e:
            # 批次7: 不再回退编造 VaR=2%, 失败如实上抛
            logger.error(f"VaR计算失败: {e}")
            raise

        return results

    def _calculate_parametric_var(self,
                                  returns: pd.Series,
                                  confidence_levels: List[float],
                                  time_horizons: List[int]) -> Dict[str, Dict]:
        """
        参数化VaR计算（假设正态分布）

        基于CFA标准的参数化方法
        """
        results = {}

        # 计算统计参数
        daily_mean = returns.mean()
        daily_vol = returns.std()

        for conf in confidence_levels:
            alpha = 1 - conf
            z_score = stats.norm.ppf(alpha)  # 标准正态分布分位数

            for horizon in time_horizons:
                # 标准时间缩放公式：VaR(T) = VaR(1) × √T
                horizon_vol = daily_vol * np.sqrt(horizon)
                horizon_mean = daily_mean * horizon

                # 批次7 标签纠正 (旧版互换):
                # 绝对VaR = 相对零收益的损失 = -(mean + z*vol)
                # 相对VaR = 相对期望收益的损失 = -z*vol
                var_absolute = -(horizon_mean + z_score * horizon_vol)
                var_relative = -z_score * horizon_vol

                # 组合键名
                key = f'VaR_{conf*100:g}%_{horizon}d'

                results[key] = {
                    'relative_var': var_relative,
                    'absolute_var': var_absolute,
                    'confidence': conf,
                    'horizon_days': horizon,
                    'annualized_vol': daily_vol * np.sqrt(self.TRADING_DAYS_PER_YEAR),
                    'z_score': z_score,
                    'method': 'parametric'
                }

        return results

    def _calculate_historical_var(self,
                                  returns: pd.Series,
                                  confidence_levels: List[float],
                                  time_horizons: List[int]) -> Dict[str, Dict]:
        """
        历史模拟VaR计算

        基于FRM标准的历史模拟方法
        """
        results = {}

        for conf in confidence_levels:
            alpha = 1 - conf
            percentile = alpha * 100

            for horizon in time_horizons:
                if horizon == 1:
                    # 单日VaR直接使用历史分位数
                    var_value = np.percentile(returns, percentile)
                else:
                    # 多日VaR：模拟持有期收益
                    if len(returns) >= horizon:
                        # 滚动窗口计算持有期收益
                        rolling_returns = (1 + returns).rolling(window=horizon).apply(lambda x: x.prod() - 1, raw=True)
                        rolling_returns = rolling_returns.dropna()

                        if len(rolling_returns) > 0:
                            var_value = np.percentile(rolling_returns, percentile)
                        else:
                            # 回退到时间缩放方法
                            var_value = np.percentile(returns, percentile) * np.sqrt(horizon)
                    else:
                        # 样本不足，使用时间缩放
                        var_value = np.percentile(returns, percentile) * np.sqrt(horizon)

                key = f'VaR_{conf*100:g}%_{horizon}d'

                # 有符号损失: 分位数为正(全盈利样本)时VaR为负,
                # abs() 会把盈利编造成损失 (批次7)
                results[key] = {
                    'relative_var': float(-(var_value - returns.mean() * horizon)),
                    'absolute_var': float(-var_value),
                    'confidence': conf,
                    'horizon_days': horizon,
                    'percentile_used': percentile,
                    'method': 'historical'
                }

        return results

    def _calculate_monte_carlo_var(self,
                                   returns: pd.Series,
                                   confidence_levels: List[float],
                                   time_horizons: List[int],
                                   num_simulations: int = 10000,
                                   random_state: int = None) -> Dict[str, Dict]:
        """
        蒙特卡洛VaR计算

        基于专业风险管理标准的MC模拟
        """
        rng = np.random.RandomState(random_state)
        results = {}

        # 入口已清洗非有限(iter224a);此处再守一道,数据不足抛错
        # 不返空 dict 让上层拼 metadata 冒充成功。
        clean_returns = returns[np.isfinite(returns)]
        if len(clean_returns) < 2:
            raise ValueError("蒙特卡洛VaR: 有效样本<2,未评估")

        daily_mean = clean_returns.mean()
        daily_vol = clean_returns.std()

        # 检验正态性假设(normaltest 须 n>=8,小样本走经验分布)
        if len(clean_returns) >= 8:
            _, p_value = stats.normaltest(clean_returns)
            if not np.isfinite(p_value):
                p_value = 0.0
        else:
            p_value = 0.0
        distribution_type = 'normal' if p_value > 0.05 else 'empirical'

        for conf in confidence_levels:
            alpha = 1 - conf

            for horizon in time_horizons:
                # 蒙特卡洛模拟
                if distribution_type == 'normal':
                    # 使用正态分布模拟
                    simulated_returns = rng.normal(
                        daily_mean * horizon,
                        daily_vol * np.sqrt(horizon),
                        num_simulations
                    )
                else:
                    # 使用经验分布重采样
                    clean_values = clean_returns.values
                    simulated_returns = np.prod(1 + rng.choice(
                        clean_values,
                        size=(num_simulations, horizon),
                        replace=True
                    ), axis=1) - 1

                # 计算VaR
                var_value = np.percentile(simulated_returns, alpha * 100)

                key = f'VaR_{conf*100:g}%_{horizon}d'

                results[key] = {
                    'relative_var': float(-(var_value - daily_mean * horizon)),
                    'absolute_var': float(-var_value),
                    'confidence': conf,
                    'horizon_days': horizon,
                    'num_simulations': num_simulations,
                    'distribution_type': distribution_type,
                    'normality_p_value': p_value,
                    'method': 'monte_carlo'
                }

        return results

    def calculate_enhanced_profit_factor(self,
                                         returns: pd.Series,
                                         method: str = 'geometric') -> Dict[str, float]:
        """
        计算增强版盈利因子

        Parameters:
        -----------
        returns : pd.Series
            交易收益率序列
        method : str
            计算方法 ['arithmetic', 'geometric', 'weighted', 'all']

        Returns:
        --------
        Dict[str, float]
            多种方法的盈利因子结果

        理论依据:
        --------
        基于量化交易专业标准：
        - 算术方法：传统的总盈利/总亏损
        - 几何方法：考虑复利效应的几何平均
        - 加权方法：按交易规模加权计算
        """
        if method not in ('arithmetic','geometric','weighted','all'):
            raise ValueError(f'未知profit_factor method拒绝假零: {method!r}')
        # iter224a:非有限/≤-100% 整批未评估——旧版 inf 赢单被静默
        # 丢弃报 PF=0、亏损<-100% 几何 PF 假值、纯赢 inf 直出且
        # 缺主字段 profit_factor/assessed。
        self._validate_returns_input(returns)
        _vals = pd.to_numeric(returns, errors='coerce')
        _invalid = int((~np.isfinite(_vals) | (_vals <= -1.0)).sum())
        results = {}
        if _invalid:
            results.update({
                'sample_size': int(len(returns) - _invalid),
                'raw_sample_size': len(returns),
                'dropped_invalid': _invalid,
                'win_rate': None, 'loss_rate': None,
                'avg_win': None, 'avg_loss': None,
                'profit_factor_arithmetic': None,
                'profit_factor_geometric': None,
                'profit_factor_weighted': None,
                'profit_factor': None, 'assessed': False,
                'degraded': True,
                'reason': 'nonfinite_or_le_minus_100pct_returns'})
            return results
        returns = _vals
        winning_trades = returns[returns > 0]
        losing_trades = returns[returns < 0]

        # 基础统计信息
        results['sample_size'] = len(returns)
        results['raw_sample_size'] = len(returns)
        results['dropped_invalid'] = 0
        results['win_rate'] = len(winning_trades) / len(returns) if len(returns) > 0 else 0
        results['loss_rate'] = len(losing_trades) / len(returns) if len(returns) > 0 else 0
        results['avg_win'] = winning_trades.mean() if len(winning_trades) > 0 else 0
        results['avg_loss'] = losing_trades.mean() if len(losing_trades) > 0 else 0

        # 处理边界情况:无赢无亏未评估,不报inf完美
        if len(losing_trades) == 0 and len(winning_trades) == 0:
            results.update({'profit_factor_arithmetic': None,
                            'profit_factor_geometric': None,
                            'profit_factor_weighted': None,
                            'profit_factor': None, 'assessed': False,
                            'reason': 'no_winning_or_losing_trades'})
            return results
        if len(losing_trades) == 0:
            # 纯赢 PF 无定义(inf 不直出),主字段与 assessed 补齐
            results.update({'profit_factor_arithmetic': None,
                            'profit_factor_geometric': None,
                            'profit_factor_weighted': None,
                            'profit_factor': None, 'assessed': False,
                            'reason': 'no_losing_trades_pf_undefined'})
            return results

        if len(winning_trades) == 0:
            results.update({'profit_factor_arithmetic': 0.0,
                            'profit_factor_geometric': 0.0,
                            'profit_factor_weighted': 0.0,
                            'profit_factor': 0.0, 'assessed': True})
            return results

        try:
            # 1. 算术平均方法（传统方法）
            if method in ['arithmetic', 'all']:
                pf_arithmetic = winning_trades.sum() / abs(losing_trades.sum())
                results['profit_factor_arithmetic'] = pf_arithmetic

            # 2. 几何平均方法（考虑复利效应）
            if method in ['geometric', 'all']:
                # 计算几何平均收益
                geometric_wins = (1 + winning_trades).prod() ** (1/len(winning_trades)) - 1
                geometric_losses = abs((1 + losing_trades).prod() ** (1/len(losing_trades)) - 1)

                if geometric_losses > 0:
                    pf_geometric = geometric_wins / geometric_losses
                    results['profit_factor_geometric'] = pf_geometric
                else:
                    results['profit_factor_geometric'] = None

            # 3. 加权方法（按收益规模加权）
            if method in ['weighted', 'all']:
                # 使用收益率的绝对值作为权重
                win_weights = winning_trades.abs()
                loss_weights = losing_trades.abs()

                weighted_win_sum = (winning_trades * win_weights).sum()
                weighted_loss_sum = (losing_trades.abs() * loss_weights).sum()

                if weighted_loss_sum > 0:
                    pf_weighted = weighted_win_sum / weighted_loss_sum
                    results['profit_factor_weighted'] = pf_weighted
                else:
                    results['profit_factor_weighted'] = None

            # 主字段恒存在(all 取算术口径);非有限结果未评估不直出
            for _k in ('profit_factor_arithmetic', 'profit_factor_geometric',
                       'profit_factor_weighted'):
                if _k in results and results[_k] is not None \
                        and not np.isfinite(results[_k]):
                    results[_k] = None
            results['profit_factor'] = results.get(
                'profit_factor_arithmetic' if method == 'all'
                else f'profit_factor_{method}')
            results['assessed'] = results['profit_factor'] is not None

            # 质量指标
            results['confidence_score'] = self._calculate_pf_confidence(winning_trades, losing_trades)

            logger.info(f"盈利因子计算完成: 方法={method}, 样本数={len(returns)}")

        except Exception as e:
            logger.error(f"盈利因子计算失败: {e}")
            # 返回安全的默认值
            results.update({
                'profit_factor_arithmetic': None,
                'profit_factor_geometric': None,
                'profit_factor_weighted': None,
                'profit_factor': None, 'assessed': False,
                'confidence_score': 0.0
            })

        return results

    def calculate_sharpe_ratio_enhanced(self,
                                        returns: pd.Series,
                                        risk_free_rate: Optional[float] = None,
                                        frequency: int = None) -> Dict[str, float]:
        """
        计算符合CFA标准的增强Sharpe比率

        Parameters:
        -----------
        returns : pd.Series
            收益率序列
        risk_free_rate : float, optional
            无风险利率（年化），默认使用实例设置
        frequency : int, optional
            年化频率，默认252个交易日

        Returns:
        --------
        Dict[str, float]
            详细的Sharpe比率分析结果

        理论依据:
        --------
        基于CFA Institute标准：
        Sharpe Ratio = (E[R] - Rf) / σ(R)
        其中 E[R] 是期望收益，Rf 是无风险利率，σ(R) 是收益率标准差
        """
        if risk_free_rate is None:
            risk_free_rate = self.risk_free_rate
        if frequency is None:
            frequency = self.TRADING_DAYS_PER_YEAR

        # 输入验证
        self._validate_returns_input(returns)

        try:
            # 计算超额收益
            daily_rf_rate = risk_free_rate / frequency
            excess_returns = returns - daily_rf_rate

            # 年化指标: geometric (arithmetic mean*frequency overstates
            # volatile series); Sharpe numerator stays mean-excess based.
            from core import risk_metrics as _rm
            annualized_return = _rm.annualized_return(
                returns.values, periods_per_year=frequency)
            annualized_excess_return = excess_returns.mean() * frequency
            annualized_volatility = returns.std() * np.sqrt(frequency)

            # Sharpe比率:波动为零/非有限未评估,不报0 Poor
            if annualized_volatility > 1e-12 and np.isfinite(annualized_volatility) and np.isfinite(annualized_excess_return):
                sharpe_ratio = annualized_excess_return / annualized_volatility
            else:
                sharpe_ratio = None

            # 计算置信区间 (基于统计推断)
            n = len(returns)
            if sharpe_ratio is None:
                confidence_95 = None
            elif n > 3:
                # Q21: sharpe_ratio here is ANNUALISED (x sqrt(frequency)).
                # Var(SR_daily) ~= (1 + SR_daily^2/2)/n, so
                # Var(SR_ann) = frequency*Var(SR_daily)
                #             = (frequency + SR_ann^2/2)/n.
                # The old sqrt((1+SR_ann^2/2)/n) understated the SE
                # (and CI) by roughly sqrt(frequency).
                sharpe_se = np.sqrt(
                    (frequency + 0.5 * sharpe_ratio**2) / n)
                # 95%置信区间
                confidence_95 = stats.norm.ppf(0.975) * sharpe_se
            else:
                confidence_95 = float('inf')

            results = {
                'sharpe_ratio': sharpe_ratio,
                'annualized_return': annualized_return,
                'annualized_excess_return': annualized_excess_return,
                'annualized_volatility': annualized_volatility,
                'risk_free_rate': risk_free_rate,
                'confidence_interval_95': confidence_95,
                'sample_size': n,
                'frequency': frequency
            }

            # 解释性等级
            if sharpe_ratio is None:
                results['performance_rating'] = 'Unknown'
                results['assessed'] = False
            elif sharpe_ratio > 3.0:
                results['performance_rating'] = 'Exceptional'
            elif sharpe_ratio > 2.0:
                results['performance_rating'] = 'Very Good'
            elif sharpe_ratio > 1.0:
                results['performance_rating'] = 'Good'
            elif sharpe_ratio > 0.5:
                results['performance_rating'] = 'Acceptable'
            else:
                results['performance_rating'] = 'Poor'

            logger.info(f"Sharpe比率计算完成: {sharpe_ratio:.3f}")

        except Exception as e:
            logger.error(f"Sharpe比率计算失败: {e}")
            results = {
                'sharpe_ratio': None,
                'annualized_return': None,
                'annualized_excess_return': None,
                'annualized_volatility': None,
                'performance_rating': 'Unknown', 'assessed': False
            }

        return results

    def calculate_maximum_drawdown_precise(self, returns: pd.Series) -> Dict[str, Union[float, pd.Timestamp, int]]:
        """
        精确计算最大回撤（符合CFA标准）

        Parameters:
        -----------
        returns : pd.Series
            收益率序列

        Returns:
        --------
        Dict[str, Union[float, pd.Timestamp, int]]
            详细的回撤分析结果

        理论依据:
        --------
        最大回撤 = max(|Peak - Trough| / Peak)
        其中Peak是历史最高点，Trough是该Peak之后的最低点
        """
        # 输入验证
        self._validate_returns_input(returns)
        # iter224a:时序门——DatetimeIndex 乱序/重复/NaT 抛错(旧版
        # 乱序负持续期、重复索引崩 TypeError);非日期索引重复/乱序
        # 按位置计算并披露 index_mode。NaN/inf/≤-100% 棒降级
        # assessed=False,不静默跳过冒充完整回撤。
        _idx = returns.index
        _is_dt = isinstance(_idx, pd.DatetimeIndex)
        if _is_dt:
            if _idx.isna().any() or _idx.duplicated().any() \
                    or not _idx.is_monotonic_increasing:
                raise ValueError("回撤收益索引须单调唯一无NaT,乱序/重复拒绝")
            _index_mode = 'datetime'
        elif _idx.duplicated().any() or not _idx.is_monotonic_increasing:
            _index_mode = 'positional'
        else:
            _index_mode = 'label'
        _vals = pd.to_numeric(returns, errors='coerce')
        _invalid = int((~np.isfinite(_vals) | (_vals <= -1.0)).sum())
        if _invalid:
            return {
                'max_drawdown': None, 'max_drawdown_pct': None,
                'peak_date': None, 'trough_date': None,
                'recovery_date': None,
                'drawdown_duration_days': None,
                'recovery_duration_days': None,
                'current_drawdown': None, 'current_drawdown_pct': None,
                'avg_drawdown': None, 'avg_drawdown_pct': None,
                'peak_to_trough_return': None,
                'num_drawdown_periods': None,
                'severity_rating': 'Unknown',
                'assessed': False, 'degraded': True,
                'dropped_invalid': _invalid,
                'sample_size': int(len(returns) - _invalid),
                'raw_sample_size': len(returns),
                'index_mode': _index_mode,
                'reason': 'nonfinite_or_le_minus_100pct_returns'}

        try:
            # 位置计算(重复标签不崩);峰值含初始净值1.0,首日亏损计入
            _r = _vals.to_numpy(dtype=float)
            _cum = np.cumprod(1.0 + _r)
            _peak_curve = np.maximum.accumulate(
                np.concatenate(([1.0], _cum)))[1:]
            _peak_curve = np.maximum(_peak_curve, 1.0)
            _dd = (_cum - _peak_curve) / _peak_curve
            _trough_pos = int(np.argmin(_dd))
            max_drawdown = float(_dd[_trough_pos])
            max_dd_abs = abs(max_drawdown)
            # 峰位:谷前累计净值最高处(含初始净值时峰位记谷位,持续期0)
            _pre = _cum[:_trough_pos + 1]
            _peak_pos = int(np.argmax(_pre)) if len(_pre) and _pre.max() >= 1.0 \
                else _trough_pos
            _peak_value = float(_peak_curve[_trough_pos])
            _recovery_pos = None
            if max_dd_abs > 0:
                _post = np.flatnonzero(_cum[_trough_pos:] >= _peak_value)
                if len(_post):
                    _recovery_pos = _trough_pos + int(_post[0])
            if _is_dt:
                _peak_date = _idx[_peak_pos]
                _trough_date = _idx[_trough_pos]
                _recovery_date = (_idx[_recovery_pos]
                                   if _recovery_pos is not None else None)
                if _recovery_pos is not None:
                    drawdown_duration = (_recovery_date - _peak_date).days
                    recovery_duration = (_recovery_date - _trough_date).days
                else:
                    drawdown_duration = (_trough_date - _peak_date).days
                    recovery_duration = None
            else:
                _peak_date = _idx[_peak_pos]
                _trough_date = _idx[_trough_pos]
                _recovery_date = (_idx[_recovery_pos]
                                   if _recovery_pos is not None else None)
                drawdown_duration = int(
                    (_recovery_pos if _recovery_pos is not None
                     else _trough_pos) - _peak_pos)
                recovery_duration = (int(_recovery_pos - _trough_pos)
                                     if _recovery_pos is not None else None)
            current_drawdown = float(abs(_dd[-1]))
            _neg = _dd[_dd < 0]
            avg_drawdown = float(abs(_neg.mean())) if len(_neg) else 0.0
            _in_dd = _dd < 0
            _periods = int((_in_dd & ~np.concatenate(
                ([False], _in_dd[:-1]))).sum())
            results = {
                'max_drawdown': max_dd_abs,
                'max_drawdown_pct': max_dd_abs * 100,
                'peak_date': _peak_date,
                'trough_date': _trough_date,
                'recovery_date': _recovery_date,
                'drawdown_duration_days': drawdown_duration,
                'recovery_duration_days': recovery_duration,
                'current_drawdown': current_drawdown,
                'current_drawdown_pct': current_drawdown * 100,
                'avg_drawdown': avg_drawdown,
                'avg_drawdown_pct': avg_drawdown * 100,
                'peak_to_trough_return': max_drawdown,
                'num_drawdown_periods': _periods,
                'assessed': True, 'degraded': False,
                'dropped_invalid': 0,
                'sample_size': len(returns),
                'raw_sample_size': len(returns),
                'index_mode': _index_mode,
            }
            if max_dd_abs > 0.5:
                results['severity_rating'] = 'Severe'
            elif max_dd_abs > 0.3:
                results['severity_rating'] = 'High'
            elif max_dd_abs > 0.15:
                results['severity_rating'] = 'Moderate'
            elif max_dd_abs > 0.05:
                results['severity_rating'] = 'Low'
            else:
                results['severity_rating'] = 'Minimal'
            logger.info(f"最大回撤计算完成: {max_dd_abs:.1%}")

        except Exception as e:
            logger.error(f"最大回撤计算失败: {e}")
            raise

        return results

    def calculate_conditional_var(self,
                                  returns: pd.Series,
                                  confidence: float = 0.95) -> Dict[str, float]:
        """
        计算条件VaR (CVaR / Expected Shortfall)

        Parameters:
        -----------
        returns : pd.Series
            收益率序列
        confidence : float
            置信度水平，默认95%

        Returns:
        --------
        Dict[str, float]
            CVaR计算结果

        理论依据:
        --------
        CVaR = E[R | R ≤ VaR]
        即超过VaR阈值的期望损失
        """
        # iter224a:confidence 域校验 + 非有限清洗(全NaN 曾报
        # CVaR=NaN 成功);有效<2 或非有限占比>50% 抛错。
        confidence = self._validate_confidence_levels([confidence])[0]
        clean, dropped = self._clean_returns(returns)

        try:
            alpha = 1 - confidence

            # 计算VaR阈值
            var_threshold = np.percentile(clean, alpha * 100)

            # 计算条件VaR:质量加权尾部,并列值不整段吞入稀释
            _sorted = np.sort(clean.values)
            _mass = alpha * len(_sorted)
            _full = int(np.floor(_mass)); _frac = _mass - _full
            _tail_sum = _sorted[:_full].sum() + (_frac * _sorted[_full] if _full < len(_sorted) else 0.0)
            cvar = _tail_sum / _mass if _mass > 0 else var_threshold
            tail_losses = clean[clean <= var_threshold]
            # 有符号损失: 尾部仍盈利时 CVaR 为负, 不 abs 编造
            cvar_signed = -float(cvar)
            if not np.isfinite(cvar_signed):
                raise ValueError("CVaR结果非有限拒绝交付")

            results = {
                'conditional_var': cvar_signed,
                'conditional_var_pct': cvar_signed * 100,
                'var_threshold': -float(var_threshold),
                'tail_expectation': cvar,
                'tail_observations': len(tail_losses),
                'tail_percentage': alpha * 100,
                'confidence': confidence,
                'sample_size': len(clean),
                'raw_sample_size': len(returns),
                'dropped_nonfinite': dropped,
                'degraded': dropped > 0,
                'assessed': True
            }

            logger.info(f"CVaR计算完成: {cvar_signed:.1%} (置信度{confidence:.0%})")

        except Exception as e:
            logger.error(f"CVaR计算失败: {e}")
            raise

        return results

    # 辅助方法
    @staticmethod
    def _validate_confidence_levels(levels) -> List[float]:
        """confidence 列表:非空、逐项有限非 bool 且∈(0,1),去重保序。"""
        if isinstance(levels, (str, bytes)) or not isinstance(
                levels, (list, tuple)) or len(levels) == 0:
            raise ValueError(f"confidence_levels须非空列表: {levels!r}")
        out = []
        for _c in levels:
            if isinstance(_c, bool) or not isinstance(
                    _c, (int, float, np.integer, np.floating)) \
                    or not np.isfinite(float(_c)) \
                    or not (0.0 < float(_c) < 1.0):
                raise ValueError(f"confidence须有限且∈(0,1): {_c!r}")
            if float(_c) not in out:
                out.append(float(_c))
        return out

    @staticmethod
    def _validate_time_horizons(horizons) -> List[int]:
        """horizon 列表:非空、正 int 非 bool、上限2520(10年),去重保序。"""
        if isinstance(horizons, (str, bytes)) or not isinstance(
                horizons, (list, tuple)) or len(horizons) == 0:
            raise ValueError(f"time_horizons须非空列表: {horizons!r}")
        out = []
        for _h in horizons:
            if isinstance(_h, bool) or not isinstance(
                    _h, (int, np.integer)) or not (1 <= int(_h) <= 2520):
                raise ValueError(f"horizon须正int且≤2520: {_h!r}")
            if int(_h) not in out:
                out.append(int(_h))
        return out

    def _clean_returns(self, returns):
        """非有限清洗:返回(有效Series, dropped数)。有效<2 或
        非有限占比>50% 抛 ValueError(未评估,不拼成功结果)。"""
        self._validate_returns_input(returns)
        _vals = pd.to_numeric(returns, errors='coerce')
        _mask = np.isfinite(_vals)
        dropped = int((~_mask).sum())
        clean = _vals[_mask]
        if len(clean) < 2:
            raise ValueError(
                f"有效收益样本<2(原始{len(returns)},非有限{dropped}),未评估")
        if dropped > len(returns) * 0.5:
            raise ValueError(
                f"非有限收益占比过高({dropped}/{len(returns)}),未评估")
        return clean, dropped

    def _validate_returns_input(self, returns: pd.Series) -> None:
        """验证收益率输入数据"""
        if not isinstance(returns, pd.Series):
            raise ValueError(f"returns须pd.Series: {type(returns).__name__}")
        if returns.empty:
            raise ValueError("收益率序列不能为空")
        if returns.dtype == bool or returns.map(
                lambda v: isinstance(v, (bool, np.bool_))).any():
            raise ValueError("returns bool拒绝冒充收益率")

        if returns.isna().sum() > len(returns) * 0.1:
            warnings.warn("数据缺失比例过高(>10%)")

        _num = pd.to_numeric(returns, errors='coerce')
        if len(_num) and np.isfinite(_num).any() \
                and abs(_num[np.isfinite(_num)]).max() > 1.0:
            warnings.warn("发现异常大的收益率值(>100%)")

        if len(returns) < 30:
            warnings.warn("样本数量较少(<30)，结果可能不够稳定")

    def _calculate_pf_confidence(self, winning_trades: pd.Series, losing_trades: pd.Series) -> float:
        """计算盈利因子的置信度分数"""
        total_trades = len(winning_trades) + len(losing_trades)

        if total_trades < 30:
            return 0.3  # 样本不足
        elif total_trades < 100:
            return 0.6  # 样本一般
        else:
            return 0.9  # 样本充足

class FinancialMetricsValidator:
    """
    金融指标算法验证框架

    提供与CFA/FRM标准对比验证功能
    """

    def __init__(self):
        self.tolerance = 0.05  # 5%误差容忍度

    def validate_var_calculation(self, calculated_var: float, expected_range: Tuple[float, float]) -> bool:
        """验证VaR计算是否在合理范围内"""
        return expected_range[0] <= calculated_var <= expected_range[1]

    def validate_sharpe_ratio(self, sharpe_ratio: float, returns: pd.Series, risk_free_rate: float) -> Dict[str, bool]:
        """验证Sharpe比率计算的合理性"""
        # 重新计算验证
        excess_return = returns.mean() * 252 - risk_free_rate
        volatility = returns.std() * np.sqrt(252)
        expected_sharpe = excess_return / volatility if volatility > 0 else 0

        error = abs(sharpe_ratio - expected_sharpe) / max(abs(expected_sharpe), 0.001)

        return {
            'calculation_correct': error < self.tolerance,
            'value_reasonable': -5 <= sharpe_ratio <= 10,  # 合理范围
            'error_percentage': error
        }

    def benchmark_against_reference(self, metrics: Dict, reference_metrics: Dict) -> Dict[str, float]:
        """与参考基准（如QuantLib）对比"""
        comparisons = {}

        for key in metrics:
            if key in reference_metrics:
                calculated = metrics[key]
                reference = reference_metrics[key]

                if isinstance(calculated, (int, float)) and isinstance(reference, (int, float)):
                    if reference != 0:
                        error = abs(calculated - reference) / abs(reference)
                        comparisons[key] = error
                    else:
                        comparisons[key] = abs(calculated)

        return comparisons
