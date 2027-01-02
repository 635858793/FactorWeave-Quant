from loguru import logger
"""
JIT编译优化器
预编译关键函数，提升性能
"""

import numpy as np
import numba
from numba import jit, njit, prange
from typing import Tuple, Dict, Any, Callable, List
import os
from pathlib import Path
import time
import threading
import shutil
from core.cost_model import DEFAULT_COST_MODEL

class JITOptimizer:
    """JIT编译优化器"""

    def __init__(self):
        self._compiled_functions = {}
        self._cache_dir = Path("cache/numba")
        self._cache_dir.mkdir(parents=True, exist_ok=True)

        # JIT优化启用状态
        self._enabled = True

        # 统计信息
        self._compile_count = 0
        self._compile_time = 0.0
        self._last_compile_time = 0.0
        self._cache_hits = 0
        self._cache_misses = 0
        self._performance_boost = None
        self._lock = threading.Lock()

        # JIT使用情况跟踪
        self._jit_usage_stats = {}
        self._jit_functions = {
            'backtest_core': '回测核心计算',
            'sharpe_ratio': '夏普比率计算',
            'max_drawdown': '最大回撤计算',
            'volatility': '波动率计算',
            'moving_average': '移动平均计算',
            'rsi': 'RSI指标计算',
            'batch_metrics': '批量指标计算'
        }

        # R7: precompiling + benchmarking at import time made every
        # import of backtest_optimizer pay tens of seconds (measured
        # >180s under load) even when no JIT path is used. Opt-in via
        # FACTOR_JIT_PRECOMPILE=1; njit functions still compile lazily
        # on first real call (and cache to disk).
        import os as _os
        if _os.environ.get("FACTOR_JIT_PRECOMPILE") == "1":
            self._precompile_functions()

    def _precompile_functions(self):
        """预编译关键函数"""
        logger.info("开始预编译JIT函数...")

        start_time = time.time()

        try:
            # 预编译回测核心函数
            self._precompile_backtest_core()

            # 预编译风险指标计算函数
            self._precompile_risk_metrics()

            # 预编译技术指标函数
            self._precompile_technical_indicators()

            compile_time = time.time() - start_time

            with self._lock:
                self._compile_time = compile_time
                self._compile_count = len(self._compiled_functions)
                self._last_compile_time = time.time()

            logger.info(f"JIT函数预编译完成，编译时间: {compile_time:.2f}s，编译函数数: {self._compile_count}")

            # 运行性能基准测试
            self._benchmark_performance()

        except Exception as e:
            logger.error(f"JIT函数预编译失败: {e}")

    def _precompile_backtest_core(self):
        """预编译回测核心函数"""
        # 使用小数据集触发编译
        test_prices = np.array([100.0, 101.0, 99.0, 102.0, 98.0])
        test_signals = np.array([0, 1, 0, -1, 0])

        # 触发编译
        _ = optimized_backtest_core(test_prices, test_signals, 100000.0, 1.0)

        self._compiled_functions['backtest_core'] = optimized_backtest_core

    def _precompile_risk_metrics(self):
        """预编译风险指标计算函数"""
        test_returns = np.array([0.01, -0.02, 0.015, -0.01, 0.005])

        # 触发编译
        _ = calculate_sharpe_ratio_jit(test_returns, 0.02)
        _ = calculate_max_drawdown_jit(test_returns)
        _ = calculate_volatility_jit(test_returns)

        self._compiled_functions.update({
            'sharpe_ratio': calculate_sharpe_ratio_jit,
            'max_drawdown': calculate_max_drawdown_jit,
            'volatility': calculate_volatility_jit
        })

    def _precompile_technical_indicators(self):
        """预编译技术指标函数"""
        test_prices = np.array([100.0, 101.0, 99.0, 102.0, 98.0, 103.0, 97.0])

        # 触发编译
        _ = moving_average_jit(test_prices, 3)
        _ = rsi_jit(test_prices, 5)

        self._compiled_functions.update({
            'moving_average': moving_average_jit,
            'rsi': rsi_jit
        })

        # 预编译额外的技术指标（从jit_indicators模块）
        try:
            from core.indicators.jit_indicators import (
                calculate_sma_jit,
                calculate_ema_jit,
                calculate_rsi_jit as rsi_jit_new,
                calculate_macd_jit,
                calculate_bollinger_bands_jit,
                calculate_atr_jit,
                calculate_stochastic_jit,
                calculate_williams_r_jit,
                batch_calculate_indicators_jit
            )

            # 触发编译
            _ = calculate_sma_jit(test_prices, 20)
            _ = calculate_ema_jit(test_prices, 20)
            _ = rsi_jit_new(test_prices, 14)
            _ = calculate_macd_jit(test_prices)
            _ = calculate_bollinger_bands_jit(test_prices)
            _ = calculate_atr_jit(test_prices, test_prices, test_prices)
            _ = calculate_stochastic_jit(test_prices, test_prices, test_prices)
            _ = calculate_williams_r_jit(test_prices, test_prices, test_prices)
            _ = batch_calculate_indicators_jit(test_prices, test_prices, test_prices, test_prices, ['sma', 'ema', 'rsi'])

            self._compiled_functions.update({
                'sma': calculate_sma_jit,
                'ema': calculate_ema_jit,
                'rsi_new': rsi_jit_new,
                'macd': calculate_macd_jit,
                'bollinger_bands': calculate_bollinger_bands_jit,
                'atr': calculate_atr_jit,
                'stochastic': calculate_stochastic_jit,
                'williams_r': calculate_williams_r_jit,
                'batch_indicators': batch_calculate_indicators_jit
            })

            # 更新JIT函数列表
            self._jit_functions.update({
                'sma': '简单移动平均计算',
                'ema': '指数移动平均计算',
                'macd': 'MACD指标计算',
                'bollinger_bands': '布林带计算',
                'atr': 'ATR指标计算',
                'stochastic': '随机指标计算',
                'williams_r': '威廉指标计算',
                'batch_indicators': '批量指标计算'
            })

            logger.info("成功预编译额外的JIT技术指标")

        except ImportError as e:
            logger.warning(f"无法导入jit_indicators模块: {e}")

    def _benchmark_performance(self):
        """运行性能基准测试，测量JIT vs Python的性能提升"""
        try:
            logger.info("开始性能基准测试...")

            # 创建测试数据集（稍大一些以获得准确结果）
            test_prices = np.random.randn(1000) * 10 + 100
            test_signals = np.random.randint(-1, 2, 1000)
            test_returns = np.random.randn(1000) * 0.01

            # 测试回测核心函数
            python_time = self._benchmark_python_backtest(test_prices, test_signals)
            jit_time = self._benchmark_jit_backtest(test_prices, test_signals)
            backtest_boost = self._calculate_boost(python_time, jit_time)

            # 测试风险指标函数
            python_time = self._benchmark_python_risk(test_returns)
            jit_time = self._benchmark_jit_risk(test_returns)
            risk_boost = self._calculate_boost(python_time, jit_time)

            # 计算平均性能提升
            avg_boost = (backtest_boost + risk_boost) / 2

            with self._lock:
                self._performance_boost = avg_boost

            logger.info(f"性能基准测试完成，回测提升: {backtest_boost:.1f}%，风险指标提升: {risk_boost:.1f}%，平均提升: {avg_boost:.1f}%")

        except Exception as e:
            logger.warning(f"性能基准测试失败: {e}")
            with self._lock:
                self._performance_boost = None  # 未测不得编造50%提升

    def _benchmark_python_backtest(self, prices: np.ndarray, signals: np.ndarray) -> float:
        """Python reference loop with identical CostModel math to the njit core."""
        start = time.time()
        cm = DEFAULT_COST_MODEL
        n = len(prices)
        positions = np.zeros(n)
        capital = np.zeros(n)
        returns = np.zeros(n)
        initial_capital = 100000.0
        position_size = 1.0
        capital[0] = initial_capital
        current_position = 0.0
        current_capital = initial_capital
        for i in range(1, n):
            signal = signals[i-1]  # causal: signal from prior bar, execute this bar
            price = prices[i]
            if signal == 1 and current_position == 0:
                shares = cm.affordable_lot_shares(current_capital * position_size, price)
                current_capital -= cm.buy_cost(shares, price)
                current_position = shares
            elif signal == -1 and current_position > 0:
                current_capital += cm.sell_proceeds(current_position, price)
                current_position = 0.0
            elif signal == -1 and current_position == 0 and cm.allow_short:
                exec_price = cm.execution_price(price, False)
                shares = (current_capital * position_size) / exec_price
                current_capital += cm.sell_proceeds(shares, price)
                current_position = -shares
            elif signal == 1 and current_position < 0:
                current_capital -= cm.buy_cost(abs(current_position), price)
                current_position = 0.0
            positions[i] = current_position
            capital[i] = current_capital + current_position * price
            if capital[i-1] != 0:
                returns[i] = (capital[i] - capital[i-1]) / capital[i-1]
        return time.time() - start

    def _benchmark_jit_backtest(self, prices: np.ndarray, signals: np.ndarray) -> float:
        """基准测试JIT版本的回测函数"""
        start = time.time()
        _ = optimized_backtest_core(prices, signals, 100000.0, 1.0)
        return time.time() - start

    def _benchmark_python_risk(self, returns: np.ndarray) -> float:
        """基准测试Python版本的风险指标函数"""
        start = time.time()

        # 夏普比率
        mean_return = np.mean(returns)
        std_return = np.std(returns)
        if std_return != 0:
            _ = (mean_return * 252 - 0.02) / (std_return * np.sqrt(252))

        # 最大回撤
        cumulative = np.cumprod(1 + returns)
        running_max = np.maximum.accumulate(cumulative)
        drawdown = (cumulative - running_max) / running_max
        _ = np.min(drawdown)

        # 波动率
        _ = np.std(returns) * np.sqrt(252)

        return time.time() - start

    def _benchmark_jit_risk(self, returns: np.ndarray) -> float:
        """基准测试JIT版本的风险指标函数"""
        start = time.time()
        _ = calculate_sharpe_ratio_jit(returns, 0.02)
        _ = calculate_max_drawdown_jit(returns)
        _ = calculate_volatility_jit(returns)
        return time.time() - start

    def _calculate_boost(self, python_time: float, jit_time: float) -> float:
        """计算性能提升比例"""
        if python_time == 0:
            return 0.0
        return ((python_time - jit_time) / python_time) * 100

    def enable(self):
        """启用JIT优化"""
        with self._lock:
            if not self._enabled:
                self._enabled = True
                logger.info("JIT优化已启用")

    def disable(self):
        """禁用JIT优化"""
        with self._lock:
            if self._enabled:
                self._enabled = False
                logger.info("JIT优化已禁用")

    def is_enabled(self) -> bool:
        """检查JIT优化是否启用"""
        with self._lock:
            return self._enabled

    def get_function(self, name: str):
        """获取预编译的函数

        如果JIT优化被禁用，则返回None

        Args:
            name: 函数名称

        Returns:
            预编译的函数，如果JIT被禁用或函数不存在则返回None
        """
        with self._lock:
            if not self._enabled:
                return None
            func = self._compiled_functions.get(name)
            if func is not None:
                self._cache_hits += 1
                
                # 记录JIT使用情况
                if name not in self._jit_usage_stats:
                    self._jit_usage_stats[name] = {
                        'call_count': 0,
                        'last_call_time': 0,
                        'function_name': self._jit_functions.get(name, name)
                    }
                self._jit_usage_stats[name]['call_count'] += 1
                self._jit_usage_stats[name]['last_call_time'] = time.time()
                
            else:
                self._cache_misses += 1

        return func

    def get_stats(self) -> Dict[str, Any]:
        """获取编译统计信息

        Returns:
            Dict[str, Any]: 包含编译统计信息的字典
                - compile_count: 编译函数数量
                - compile_time: 总编译时间（秒）
                - last_compile_time: 最后一次编译时间戳
                - performance_boost: 性能提升比例（百分比）
                - cache_hits: 缓存命中次数
                - cache_misses: 缓存未命中次数
        """
        with self._lock:
            return {
                'compile_count': self._compile_count,
                'compile_time': self._compile_time,
                'last_compile_time': self._last_compile_time,
                'performance_boost': self._performance_boost,
                'cache_hits': self._cache_hits,
                'cache_misses': self._cache_misses
            }

    def get_cache_stats(self) -> Dict[str, Any]:
        """获取缓存统计信息

        Returns:
            Dict[str, Any]: 包含缓存统计信息的字典
                - hit_rate: 缓存命中率（百分比）
                - cache_size: 缓存总大小（字节）
                - cache_size_mb: 缓存总大小（MB）
                - cache_files: 缓存文件数量
        """
        with self._lock:
            total_requests = self._cache_hits + self._cache_misses
            hit_rate = (self._cache_hits / total_requests * 100) if total_requests > 0 else None  # 零样本未评估不报假0

        cache_size = 0
        cache_files = 0

        if self._cache_dir.exists():
            try:
                for cache_file in self._cache_dir.glob('*.nbc'):
                    cache_size += cache_file.stat().st_size
                    cache_files += 1
            except Exception as e:
                logger.warning(f"扫描缓存目录失败: {e}")

        return {
            'hit_rate': hit_rate,
            'cache_size': cache_size,
            'cache_size_mb': cache_size / (1024 * 1024),
            'cache_files': cache_files
        }

    def get_optimization_level(self) -> int:
        """获取Numba优化等级

        Returns:
            int: 优化等级（0=O0, 1=O1, 2=O2, 3=O3）
                  Numba默认使用O2优化级别
        """
        return 2

    def get_execution_efficiency(self) -> float:
        """获取执行效率

        执行效率基于缓存命中率和性能提升计算：
        - 基础效率：10%（即使没有缓存也有一定效率）
        - 缓存命中率贡献：80%（缓存命中率高说明JIT有效）
        - 性能提升贡献：10%（实际性能提升）

        Returns:
            float: 执行效率（0-100之间的百分比）
        """
        with self._lock:
            total_requests = self._cache_hits + self._cache_misses
            hit_rate = (self._cache_hits / total_requests * 100) if total_requests > 0 else 0.0

        if total_requests == 0 and self._performance_boost is None:
            return None  # 未测不得编造基础效率
        cache_efficiency = hit_rate * 0.8
        import math as _m
        _boost = self._performance_boost
        if _boost is not None and (isinstance(_boost, bool) or not isinstance(_boost, (int, float)) or not _m.isfinite(_boost)):
            return None
        performance_efficiency = (max(0.0, min(_boost, 100.0)) * 0.1
                                  if _boost is not None else 0.0)
        return min(cache_efficiency + performance_efficiency, 100.0)

    def clear_cache(self):
        """清理JIT编译缓存和重置统计信息

        清理操作包括：
        1. 删除cache/numba/目录下的所有缓存文件
        2. 重置编译统计信息
        3. 重新创建缓存目录
        """
        with self._lock:
            try:
                # 删除缓存目录
                if self._cache_dir.exists():
                    shutil.rmtree(self._cache_dir)
                    logger.info(f"已删除JIT缓存目录: {self._cache_dir}")

                # 重新创建缓存目录
                self._cache_dir.mkdir(parents=True, exist_ok=True)

                # 重置统计信息
                self._compile_count = 0
                self._compile_time = 0.0
                self._last_compile_time = 0.0
                self._cache_hits = 0
                self._cache_misses = 0
                self._performance_boost = None
                self._jit_usage_stats = {}
                self._compiled_functions = {}
                # _jit_functions为名称映射保留,但已编译注册表清空后get_function不得返旧函数
                logger.info("JIT缓存已清理，统计信息已重置")

            except Exception as e:
                logger.error(f"清理JIT缓存失败: {e}")
                raise

    def get_jit_usage(self) -> Dict[str, Any]:
        """获取JIT使用情况

        Returns:
            Dict[str, Any]: 包含JIT使用情况的字典
                - functions: 已编译的函数列表
                - usage_stats: 各函数的使用统计
                - total_calls: 总调用次数
                - most_used: 最常用的函数
                - last_used: 最近使用的函数
        """
        with self._lock:
            total_calls = sum(stats['call_count'] for stats in self._jit_usage_stats.values())
            
            # 找出最常用的函数
            most_used = None
            max_calls = 0
            for name, stats in self._jit_usage_stats.items():
                if stats['call_count'] > max_calls:
                    max_calls = stats['call_count']
                    most_used = name
            
            # 找出最近使用的函数
            last_used = None
            last_time = 0
            for name, stats in self._jit_usage_stats.items():
                if stats['last_call_time'] > last_time:
                    last_time = stats['last_call_time']
                    last_used = name
            
            return {
                'functions': list(self._compiled_functions.keys()),
                'function_names': dict(self._jit_functions),  # 副本防活引用塞名
                'usage_stats': __import__('copy').deepcopy(self._jit_usage_stats),
                'total_calls': total_calls,
                'most_used': most_used,
                'most_used_name': self._jit_functions.get(most_used, most_used) if most_used else None,
                'most_used_count': max_calls,
                'last_used': last_used,
                'last_used_name': self._jit_functions.get(last_used, last_used) if last_used else None,
                'last_used_time': last_time
            }

    def register_auto_jit_function(self, name: str, func: Callable, description: str = "", category: str = "auto"):
        """注册AutoJIT装饰器的函数
        
        Args:
            name: 函数名称
            func: 函数（可以是JIT版本或原始版本）
            description: 函数描述
            category: 函数分类
        """
        # iter219:照 auto_jit_decorator 口径校验 name/func/
        # description/category,零校验不得让非 callable/非字符串入表
        import inspect as _ins_jit
        _u = func
        while hasattr(_u, 'func'):
            _u = _u.func
        if not callable(func) or _ins_jit.iscoroutinefunction(_u) \
                or _ins_jit.isasyncgenfunction(_u) \
                or _ins_jit.isgeneratorfunction(_u):
            raise TypeError('JITOptimizer注册须同步callable,async/生成器拒绝')
        if not isinstance(name, str) or not name.strip() \
                or len(name.strip()) > 512:
            raise ValueError('JITOptimizer函数名须非空字符串')
        name = name.strip()
        if not isinstance(description, str) or len(description) > 1024:
            raise ValueError('JITOptimizer description须字符串且≤1024')
        if not isinstance(category, str) or not category.strip() \
                or len(category.strip()) > 128:
            raise ValueError('JITOptimizer category须非空字符串')
        category = category.strip()
        with self._lock:
            # 裸名串扰防护: 同名不同函数消歧新名不覆写(含内置指标)
            _existing = self._compiled_functions.get(name)
            if _existing is not None and _existing is not func:
                _qual = f"{getattr(func, '__module__', '?')}.{getattr(func, '__qualname__', name)}"
                _base=f"{name}@{_qual}"; name=_base; _n=2
                while name in self._compiled_functions and self._compiled_functions[name] is not func:
                    name=f"{_base}#{_n}"; _n+=1
                logger.warning(f"JITOptimizer名称冲突,已消歧注册为: {name}")
            # iter219:容量检查移消歧定名后,消歧新名不得绕过 512
            if name not in self._compiled_functions and len(self._compiled_functions)>=512:
                raise ValueError('JIT注册表超512上限')
            # 同名同函数异描述拒绝静默覆盖(统计 function_name 会陈旧)
            if name in self._compiled_functions \
                    and name in self._jit_functions \
                    and self._jit_functions.get(name) != description:
                raise ValueError(
                    f'JITOptimizer同名异描述拒绝静默覆盖: {name}')
            self._compiled_functions[name] = func
            self._jit_functions[name] = description

            # 初始化使用统计;已有统计同步 function_name 防陈旧
            if name not in self._jit_usage_stats:
                self._jit_usage_stats[name] = {
                    'call_count': 0,
                    'last_call_time': 0,
                    'function_name': description
                }
            else:
                self._jit_usage_stats[name]['function_name'] = description
            
            self._compile_count = len(self._compiled_functions)
            
            logger.info(f"已注册AutoJIT函数: {name} ({category})"); return name

    def import_from_auto_jit(self):
        """从AutoJIT系统导入所有函数"""
        try:
            from backtest.auto_jit_decorator import auto_jit_instance
            
            # 获取所有AutoJIT函数
            auto_jit_functions = auto_jit_instance.get_all_functions()
            
            imported_count = 0
            for name, func_info in auto_jit_functions.items():
                _before=set(self._compiled_functions)
                _reg=self.register_auto_jit_function(name=name,func=func_info['jit'],description=func_info['description'],category=func_info['category'])
                if _reg not in _before: imported_count += 1
            
            logger.info(f"从AutoJIT系统导入了 {imported_count} 个函数")
            
            return imported_count
            
        except ImportError as e:
            logger.warning(f"无法导入AutoJIT系统: {e}")
            self.last_import_error = str(e)
            return -1  # 故障与导入0个区分

    def auto_discover_and_register(self, module_name: str, pattern: str = "calculate_") -> List[str]:
        """自动发现并注册模块中的函数
        
        Args:
            module_name: 模块名称
            pattern: 函数名匹配模式
        
        Returns:
            注册的函数名称列表
        """
        try:
            from backtest.auto_jit_decorator import discover_and_register
            
            # 使用AutoJIT的自动发现功能
            registered = discover_and_register(module_name, pattern)
            
            # 导入新注册的函数
            self.import_from_auto_jit()
            
            return registered
            
        except ImportError as e:
            logger.warning(f"无法使用AutoJIT自动发现功能: {e}")
            self.last_discover_error = str(e)
            return None  # 故障与发现0个区分

# 优化的回测核心函数
@njit(cache=True, parallel=False)  # 序列依赖不能并行;不用fastmath:其有限性假设击穿isfinite守门(NaN价假成交/Inf价假0收益)
def optimized_backtest_core(prices: np.ndarray, signals: np.ndarray,
                            initial_capital: float, position_size: float,
                            commission_pct: float = DEFAULT_COST_MODEL.commission_pct,
                            slippage_pct: float = DEFAULT_COST_MODEL.slippage_pct,
                            min_commission: float = DEFAULT_COST_MODEL.min_commission,
                            stamp_tax_pct: float = DEFAULT_COST_MODEL.stamp_tax_pct,
                            transfer_fee_pct: float = DEFAULT_COST_MODEL.transfer_fee_pct,
                            allow_short: bool = DEFAULT_COST_MODEL.allow_short,
                                  lot_size: float = float(DEFAULT_COST_MODEL.lot_size),
                                  lot_step: float = float(DEFAULT_COST_MODEL.lot_size)) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """JIT backtest core. Costs mirror core.cost_model.CostModel exactly:
    adverse slippage, min commission, sell-only stamp tax, transfer fee;
    A-share short opening rejected unless allow_short.
    WARNING benchmark-only core: NO market-rule gates (price limits,
    suspension, volume, T+1); results are not comparable to the gated
    unified engine and must not drive capital decisions."""
    n = len(prices)
    if (not np.isfinite(initial_capital) or initial_capital <= 0
            or not np.isfinite(position_size) or position_size <= 0 or position_size > 1.0
            or not np.isfinite(commission_pct) or commission_pct < 0
            or not np.isfinite(slippage_pct) or slippage_pct < 0 or slippage_pct >= 1.0
            or not np.isfinite(min_commission) or min_commission < 0
            or not np.isfinite(stamp_tax_pct) or stamp_tax_pct < 0
            or not np.isfinite(transfer_fee_pct) or transfer_fee_pct < 0):
        return (np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64),
                np.zeros(0, dtype=np.float64))
    if (not np.isfinite(lot_size) or lot_size <= 0 or not np.isfinite(lot_step) or lot_step <= 0):
        return (np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64),
                np.zeros(0, dtype=np.float64))
    if n == 0 or len(signals) != n:  # 长度先于索引,短信号不得越界/静默空结果
        return (np.zeros(0, dtype=np.float64),
                np.zeros(0, dtype=np.float64),
                np.zeros(0, dtype=np.float64))
    for _i in range(n):
        if not np.isfinite(prices[_i]) or prices[_i] <= 0 or not np.isfinite(signals[_i]) \
                or (signals[_i] != -1.0 and signals[_i] != 0.0 and signals[_i] != 1.0):
            return (np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64),
                    np.zeros(0, dtype=np.float64))
    positions = np.zeros(n, dtype=np.float64)
    capital = np.zeros(n, dtype=np.float64)
    returns = np.zeros(n, dtype=np.float64)
    capital[0] = initial_capital
    current_position = 0.0
    current_capital = initial_capital
    for i in range(1, n):
        signal = signals[i-1]  # causal: signal from prior bar, execute this bar
        price = prices[i]
        if signal == 1 and current_position == 0:  # buy open (no stamp)
            exec_price = price * (1.0 + slippage_pct)
            budget = current_capital * position_size
            shares = budget / (exec_price * (1.0 + commission_pct + transfer_fee_pct))
            if shares * exec_price * commission_pct < min_commission:
                shares = (budget - min_commission) / (exec_price * (1.0 + transfer_fee_pct)) if budget > min_commission else 0.0
            shares = (lot_size + np.floor((shares - lot_size) / lot_step) * lot_step) if (lot_size > 1 and shares >= lot_size) else (0.0 if lot_size > 1 else shares)
            value = shares * exec_price
            # Zero-share (budget <= min commission) is a non-trade: no fee.
            fee = (max(value * commission_pct, min_commission)
                   + value * transfer_fee_pct) if shares > 0 else 0.0
            current_position = shares
            current_capital -= value + fee
        elif signal == -1 and current_position > 0:  # sell close (stamp)
            exec_price = price * (1.0 - slippage_pct)
            value = current_position * exec_price
            fee = max(value * commission_pct, min_commission) + value * (stamp_tax_pct + transfer_fee_pct)
            current_capital += value - fee
            current_position = 0.0
        elif signal == -1 and current_position == 0 and allow_short:  # short open (stamp)
            exec_price = price * (1.0 - slippage_pct)
            # Size incl. fees (was budget/exec_price, fees then overdrew).
            budget = current_capital * position_size
            shares = budget / (exec_price * (1.0 + commission_pct
                                             + stamp_tax_pct + transfer_fee_pct))
            if shares * exec_price * commission_pct < min_commission:
                shares = (budget - min_commission) / (
                    exec_price * (1.0 + stamp_tax_pct + transfer_fee_pct)
                ) if budget > min_commission else 0.0
            shares = (lot_size + np.floor((shares - lot_size) / lot_step) * lot_step) if (lot_size > 1 and shares >= lot_size) else (0.0 if lot_size > 1 else shares)
            value = shares * exec_price
            fee = (max(value * commission_pct, min_commission)
                   + value * (stamp_tax_pct + transfer_fee_pct)) if shares > 0 else 0.0
            current_position = -shares
            current_capital += value - fee
        elif signal == 1 and current_position < 0:  # cover (no stamp)
            exec_price = price * (1.0 + slippage_pct)
            value = abs(current_position) * exec_price
            fee = max(value * commission_pct, min_commission) + value * transfer_fee_pct
            current_capital -= value + fee
            current_position = 0.0
        positions[i] = current_position
        capital[i] = current_capital + current_position * price
        if capital[i-1] != 0:
            returns[i] = (capital[i] - capital[i-1]) / capital[i-1]
    return positions, capital, returns

_optimized_backtest_core_njit = optimized_backtest_core

# 并行优化的风险指标计算
@njit(cache=True)  # 不用fastmath:isfinite守门是承重的
def calculate_sharpe_ratio_jit(returns: np.ndarray, risk_free_rate: float = 0.02) -> float:
    """计算夏普比率（JIT优化）"""
    n = len(returns)
    if n < 2 or not np.isfinite(risk_free_rate):
        return np.nan  # undefined, not a measured zero
    for _i in range(n):  # 收益域:有限且单期>=-1,非法整组未评估
        if not np.isfinite(returns[_i]) or returns[_i] < -1.0:
            return np.nan
    _scale = 0.0
    for _i in range(n):
        _a = returns[_i] if returns[_i] >= 0 else -returns[_i]
        if _a > _scale:
            _scale = _a
    if _scale == 0.0:
        return np.nan
    _mean_s = 0.0
    for _i in range(n):
        _mean_s += returns[_i] / _scale
    _mean_s /= n
    _var_s = 0.0
    for _i in range(n):
        _d = returns[_i] / _scale - _mean_s
        _var_s += _d * _d
    _var_s /= (n - 1)  # Sample std (ddof=1), matching risk_metrics
    std_return = np.sqrt(_var_s)
    if std_return < 1e-12:
        return np.nan  # zero-variance Sharpe undefined
    excess_mean = _mean_s - (risk_free_rate / 252.0) / _scale
    _out = excess_mean / std_return * np.sqrt(252.0)
    return _out if np.isfinite(_out) else np.nan

_calculate_sharpe_ratio_jit_njit = calculate_sharpe_ratio_jit

@njit(cache=True)  # 不用fastmath:isfinite守门是承重的
def calculate_max_drawdown_jit(returns: np.ndarray) -> float:
    """计算最大回撤（JIT优化）"""
    if len(returns) == 0:
        return np.nan
    for _i in range(len(returns)):  # 单期<-100%回撤>1是坏数据
        if not np.isfinite(returns[_i]) or returns[_i] < -1.0:
            return np.nan

    # 对数权益防cumprod溢出inf/inf;峰值种子1.0(log 0)
    _log_eq = 0.0
    _log_peak = 0.0
    _worst = 0.0
    for i in range(len(returns)):
        if returns[i] == -1.0:
            return 1.0  # 权益归零,最大回撤100%
        _log_eq += np.log1p(returns[i])
        if _log_eq > _log_peak:
            _log_peak = _log_eq
        _dd = np.expm1(_log_eq - _log_peak) if _log_eq < _log_peak else 0.0
        if _dd < _worst:
            _worst = _dd
    return -_worst + 0.0  # positive fraction, mirrors core.risk_metrics

_calculate_max_drawdown_jit_njit = calculate_max_drawdown_jit

@njit(cache=True)  # 不用fastmath:isfinite守门是承重的
def calculate_volatility_jit(returns: np.ndarray) -> float:
    """计算波动率（JIT优化）"""
    n = len(returns)
    if n < 2:
        return np.nan  # undefined, not a measured zero
    for _i in range(n):
        if not np.isfinite(returns[_i]) or returns[_i] < -1.0:
            return np.nan
    _scale = 0.0
    for _i in range(n):
        _a = returns[_i] if returns[_i] >= 0 else -returns[_i]
        if _a > _scale:
            _scale = _a
    if _scale == 0.0:
        return 0.0
    _mean_s = 0.0
    for _i in range(n):
        _mean_s += returns[_i] / _scale
    _mean_s /= n
    _var_s = 0.0
    for _i in range(n):
        _d = returns[_i] / _scale - _mean_s
        _var_s += _d * _d
    _var_s /= (n - 1)  # ddof=1
    _out = np.sqrt(_var_s) * _scale * np.sqrt(252.0)
    return _out if np.isfinite(_out) else np.nan

_calculate_volatility_jit_njit = calculate_volatility_jit

# 技术指标函数
@njit(cache=True)
def moving_average_jit(prices: np.ndarray, window: int) -> np.ndarray:
    """移动平均:滑动和O(n)(原O(n*window));含非有限窗口NaN,移出后恢复。
    不用fastmath:其有限性假设会优化掉NaN检查。"""
    n = len(prices)
    ma = np.full(n, np.nan, dtype=np.float64)
    if window <= 0 or n < window:
        return ma
    running = 0.0
    bad = 0
    for i in range(n):
        v = prices[i]
        if np.isnan(v) or np.isinf(v) or v < 0:
            bad += 1
        else:
            running += v
        out = i - window
        if out >= 0:
            ov = prices[out]
            if np.isnan(ov) or np.isinf(ov) or ov < 0:
                bad -= 1
            else:
                running -= ov
        if i >= window - 1 and bad == 0:
            ma[i] = running / window
    return ma

_moving_average_jit_njit = moving_average_jit

@njit(cache=True)
def rsi_jit(prices: np.ndarray, window: int = 14) -> np.ndarray:
    """RSI:Wilder递推;坏价窗口输出NaN但状态不毒化,坏段后以有效delta续推恢复。
    原实现坏窗把avg置NaN致永久NaN,且逐窗扫描O(n*window)。不用fastmath。"""
    n = len(prices)
    rsi = np.full(n, np.nan, dtype=np.float64)
    if window <= 0 or n < window + 1:
        return rsi
    # bad前缀计数判窗O(1)
    bad_pref = np.zeros(n + 1, dtype=np.int64)
    for i in range(n):
        bad_pref[i + 1] = bad_pref[i] + (1 if (np.isnan(prices[i]) or np.isinf(prices[i]) or prices[i] < 0) else 0)
    avg_gain = 0.0
    avg_loss = 0.0
    seed = 0
    seeded = False
    for i in range(1, n):
        if bad_pref[i + 1] - bad_pref[i - 1] > 0:
            continue  # delta含坏价:跳过,不更新状态
        delta = prices[i] - prices[i - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        if not seeded:
            avg_gain += gain; avg_loss += loss; seed += 1
            if seed < window:
                continue
            avg_gain /= window; avg_loss /= window; seeded = True
        else:
            avg_gain = (avg_gain * (window - 1) + gain) / window
            avg_loss = (avg_loss * (window - 1) + loss) / window
        if bad_pref[i + 1] - bad_pref[max(0, i - window)] > 0:
            continue  # 窗口含坏价:未评估,不冒充
        if avg_loss == 0.0:
            rsi[i] = 100.0 if avg_gain > 0.0 else 50.0
        elif avg_gain == 0.0:
            rsi[i] = 0.0
        else:
            rs = avg_gain / avg_loss
            rsi[i] = 100.0 - (100.0 / (1.0 + rs))
    return rsi

_rsi_jit_njit = rsi_jit

@njit(cache=True, parallel=True)  # 不用fastmath:isfinite守门是承重的
def batch_calculate_metrics(returns_matrix: np.ndarray) -> np.ndarray:
    """批量计算多个策略的指标（JIT优化）"""
    n_strategies, n_periods = returns_matrix.shape
    metrics = np.full((n_strategies, 4), np.nan)  # undefined until measured
    if n_periods == 0:
        return metrics

    for i in prange(n_strategies):
        returns = returns_matrix[i, :]
        _bad = False
        for _k in range(len(returns)):
            if not np.isfinite(returns[_k]) or returns[_k] < -1.0:
                _bad = True
                break
        if _bad:
            continue  # 整行未评估NaN,总收益不以坏行复利交付

        # Sharpe比率
        metrics[i, 0] = _calculate_sharpe_ratio_jit_njit(returns)

        # 最大回撤
        metrics[i, 1] = _calculate_max_drawdown_jit_njit(returns)

        # 波动率
        metrics[i, 2] = _calculate_volatility_jit_njit(returns)

        # 总收益率:对数复利防溢出inf,非有限整行未评估由包装层清行
        _log_g = 0.0
        _wiped = False
        for _k in range(len(returns)):
            if returns[_k] == -1.0:
                _wiped = True
                break
            _log_g += np.log1p(returns[_k])
        metrics[i, 3] = -1.0 if _wiped else (
            np.expm1(_log_g) if _log_g < 709.0 else np.inf)

    return metrics

_batch_calculate_metrics_njit = batch_calculate_metrics

# ---- Python 入口/出口门(iter199):njit 前校验一维/长度/dtype/有限,
# bool/object/字符串不得强转成价格/信号成交;指标非有限整行未评估。
# 上方 njit 原名定义保留(源码抽取测试),此处同名包装层覆盖对外入口。
def _jit_1d(values, name):
    _arr = np.asarray(values)
    if _arr.dtype == object or _arr.dtype.kind in 'bUSc':
        raise ValueError(f'{name} dtype非法拒绝强转: {_arr.dtype}')
    if _arr.ndim != 1:
        raise ValueError(f'{name} 须一维: ndim={_arr.ndim}')
    return np.asarray(_arr, dtype=np.float64)


def _jit_window(window):
    if isinstance(window, bool) or type(window).__name__ == 'bool_' \
            or not isinstance(window, (int, np.integer)) or int(window) <= 0:
        raise ValueError(f'window须正整数: {window!r}')
    return int(window)


def optimized_backtest_core(prices, signals, initial_capital, position_size,
                            commission_pct=DEFAULT_COST_MODEL.commission_pct,
                            slippage_pct=DEFAULT_COST_MODEL.slippage_pct,
                            min_commission=DEFAULT_COST_MODEL.min_commission,
                            stamp_tax_pct=DEFAULT_COST_MODEL.stamp_tax_pct,
                            transfer_fee_pct=DEFAULT_COST_MODEL.transfer_fee_pct,
                            allow_short=DEFAULT_COST_MODEL.allow_short,
                            lot_size=float(DEFAULT_COST_MODEL.lot_size),
                            lot_step=float(DEFAULT_COST_MODEL.lot_size)):
    _p = _jit_1d(prices, 'prices')
    _s = _jit_1d(signals, 'signals')
    if len(_p) != len(_s):
        raise ValueError(f'prices/signals长度不一致拒绝静默空结果: {len(_p)} vs {len(_s)}')
    if len(_p) and (not np.isfinite(_p).all() or (_p <= 0).any()):
        raise ValueError('prices须有限正数,坏价拒绝成交')
    if len(_s) and (not np.isfinite(_s).all()
                    or not np.isin(_s, (-1.0, 0.0, 1.0)).all()):
        raise ValueError('signals须精确-1/0/1,分数/坏信号拒绝成交')
    for _v in (initial_capital, position_size, commission_pct, slippage_pct,
               min_commission, stamp_tax_pct, transfer_fee_pct, lot_size, lot_step):
        if isinstance(_v, bool) or type(_v).__name__ == 'bool_' \
                or not isinstance(_v, (int, float, np.integer, np.floating)):
            raise ValueError(f'回测标量参数类型非法拒绝bool/字符串强转: {_v!r}')
    # 范围校验在 wrapper 抛错:njit 内静默返空数组会让非法标量
    # (负资本/NaN/仓位>1/负佣金)冒充空回测结果
    import math as _math_jit
    _ranges = (
        ('initial_capital', initial_capital, lambda _v: _v > 0),
        ('position_size', position_size, lambda _v: 0 < _v <= 1.0),
        ('commission_pct', commission_pct, lambda _v: _v >= 0),
        ('slippage_pct', slippage_pct, lambda _v: 0 <= _v < 1.0),
        ('min_commission', min_commission, lambda _v: _v >= 0),
        ('stamp_tax_pct', stamp_tax_pct, lambda _v: _v >= 0),
        ('transfer_fee_pct', transfer_fee_pct, lambda _v: _v >= 0),
        ('lot_size', lot_size, lambda _v: _v > 0),
        ('lot_step', lot_step, lambda _v: _v > 0),
    )
    for _name, _v, _ok in _ranges:
        if not _math_jit.isfinite(float(_v)) or not _ok(float(_v)):
            raise ValueError(f'回测标量参数范围非法: {_name}={_v!r}')
    if not isinstance(allow_short, (bool, np.bool_)):
        raise ValueError(f'allow_short须bool: {allow_short!r}')
    _out = _optimized_backtest_core_njit(
        _p, _s, float(initial_capital), float(position_size),
        float(commission_pct), float(slippage_pct), float(min_commission),
        float(stamp_tax_pct), float(transfer_fee_pct), bool(allow_short),
        float(lot_size), float(lot_step))
    if len(_p) and any(len(_a) != len(_p) for _a in _out):
        raise ValueError(
            f'回测核心输出长度与输入不一致拒绝静默空结果: '
            f'{[len(_a) for _a in _out]} vs {len(_p)}')
    if len(_out[0]) and not all(np.isfinite(_a).all() for _a in _out):
        raise ValueError('回测核心输出非有限(溢出),拒绝交付假结果')
    return _out


def calculate_sharpe_ratio_jit(returns, risk_free_rate=0.02):
    _r = _jit_1d(returns, 'returns')
    if isinstance(risk_free_rate, bool) or type(risk_free_rate).__name__ == 'bool_' \
            or not isinstance(risk_free_rate, (int, float, np.integer, np.floating)):
        raise ValueError(f'risk_free_rate类型非法: {risk_free_rate!r}')
    _v = float(_calculate_sharpe_ratio_jit_njit(_r, float(risk_free_rate)))
    return _v if np.isfinite(_v) else float('nan')


def calculate_max_drawdown_jit(returns):
    _v = float(_calculate_max_drawdown_jit_njit(_jit_1d(returns, 'returns')))
    return _v if np.isfinite(_v) else float('nan')


def calculate_volatility_jit(returns):
    _v = float(_calculate_volatility_jit_njit(_jit_1d(returns, 'returns')))
    return _v if np.isfinite(_v) else float('nan')


def moving_average_jit(prices, window):
    _p = _jit_1d(prices, 'prices').copy()
    _w = _jit_window(window)
    _finite = np.isfinite(_p) & (_p > 0)
    _scale = float(np.max(_p[_finite])) if _finite.any() else 1.0
    if _scale > 1e150:  # 尺度归一防滑动和溢出inf假均线
        _out = _moving_average_jit_njit(_p / _scale, _w) * _scale
    else:
        _out = _moving_average_jit_njit(_p, _w)
    return np.where(np.isfinite(_out), _out, np.nan)


def rsi_jit(prices, window=14):
    _p = _jit_1d(prices, 'prices')
    _out = _rsi_jit_njit(_p, _jit_window(window))
    return np.where(np.isfinite(_out), _out, np.nan)


def batch_calculate_metrics(returns_matrix):
    _m = np.asarray(returns_matrix)
    if _m.dtype == object or _m.dtype.kind in 'bUSc':
        raise ValueError(f'returns_matrix dtype非法拒绝强转: {_m.dtype}')
    if _m.ndim != 2:
        raise ValueError(f'returns_matrix须二维: ndim={_m.ndim}')
    _out = np.asarray(_batch_calculate_metrics_njit(
        np.asarray(_m, dtype=np.float64)), dtype=np.float64)
    # 出口有限性门:任一指标NaN/inf(溢出/零方差/坏行)整行未评估,
    # 不得其余指标冒充完整行交付
    _bad_rows = ~np.isfinite(_out).all(axis=1) if _out.size else np.zeros(0, dtype=bool)
    if _bad_rows.any():
        _out[_bad_rows] = np.nan
    return _out


# 全局JIT优化器实例
jit_optimizer = JITOptimizer()
