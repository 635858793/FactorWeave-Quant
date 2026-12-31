import sys
import numpy as np
import pandas as pd
from typing import Optional, Dict, Any
from .containers import ServiceContainer
from loguru import logger
from .services.backtest_result_manager import BacktestResultManager, BacktestResult
import time

# 修复PyQt5导入
try:
    from PyQt5.QtCore import QObject, pyqtSignal
except ImportError:
    # 兼容处理，避免在非GUI环境下导入失败
    class QObject:
        pass
    
    def pyqtSignal(*args, **kwargs):
        return lambda x: x

# 重构后的交易控制器 - 使用服务架构

class TradingController(QObject):
    """
    交易控制器 - 重构版本

    使用ServiceContainer获取TradingService，符合插件架构原则
    """
    signal_updated = pyqtSignal(dict)
    log_updated = pyqtSignal(str)
    position_updated = pyqtSignal(dict)
    risk_updated = pyqtSignal(dict)
    market_updated = pyqtSignal(dict)
    backtest_updated = pyqtSignal(dict)

    def __init__(self, service_container: ServiceContainer):
        super().__init__()
        self.service_container = service_container
        # 纯Loguru架构，移除log_manager依赖

        # 获取交易服务
        self._trading_service = None
        self._trading_engine = None
        self._unified_data_manager = None
        self._backtest_result_manager = None

        self.current_strategy = None
        from collections import deque as _dq
        self._order_queue = _dq(maxlen=1000)
        import threading as _th
        self._order_queue_lock = _th.Lock()

        # 初始化服务
        self._initialize_services()
        
        # 获取 BacktestResultManager 单例
        self._backtest_result_manager = self._get_backtest_result_manager()

    def _initialize_services(self):
        """初始化服务依赖"""
        try:
            # 获取交易服务
            from .services.trading_service import TradingService
            self._trading_service = self.service_container.resolve(TradingService)

            # 获取交易引擎
            from .trading_engine import TradingEngine
            self._trading_engine = self.service_container.resolve(TradingEngine)

            # 获取统一数据管理器
            from .services.unified_data_manager import UnifiedDataManager
            self._unified_data_manager = self.service_container.resolve(UnifiedDataManager)

            logger.info("交易控制器服务依赖初始化完成")

        except Exception as e:
            logger.error(f"交易控制器服务依赖初始化失败: {e}")

    def _get_backtest_result_manager(self):
        """从服务容器获取 BacktestResultManager 单例"""
        try:
            from core.services.backtest_result_manager import BacktestResultManager
            return self.service_container.resolve(BacktestResultManager)
        except Exception as e:
            logger.warning(f"无法从服务容器获取BacktestResultManager，回退到直接创建: {e}")
            # HVD-241-P0-C-2c (R241-C 子智能体): 容器 resolve 失败时禁止裸建
            # Why: 裸建实例不注册容器 → 退出链无人 dispose → DuckDB 连接引用泄漏
            # Fix: return None, 调用方已有 None 容错 (R241-C 审计确认)
            return None

    def initialize(self):
        """Initialize the trading controller"""
        try:
            logger.info("Initializing trading controller...")

            if self._trading_service:
                # 初始化交易服务
                if hasattr(self._trading_service, 'initialize'):
                    self._trading_service.initialize()

            self.log_updated.emit("交易控制器初始化完成")

        except Exception as e:
            logger.error(f"Failed to initialize trading controller: {str(e)}")
            self.log_updated.emit(f"交易控制器初始化失败: {str(e)}")
            raise

    def cleanup(self):
        """Clean up resources"""
        try:
            logger.info("Cleaning up trading controller...")

            if self._trading_service and hasattr(self._trading_service, 'cleanup'):
                self._trading_service.cleanup()

            if self._trading_engine and hasattr(self._trading_engine, 'cleanup'):
                self._trading_engine.cleanup()

            self.log_updated.emit("交易控制器清理完成")

        except Exception as e:
            logger.error(f"Failed to cleanup trading controller: {str(e)}")

    @property
    def order_queue(self):
        # 只返快照:外部append未经check_risk信号/清空队列不得发生
        with self._order_queue_lock:
            return list(self._order_queue)

    def handle_signal(self, signal):
        """处理交易信号"""
        try:
            # 添加风险控制检查
            if self.check_risk(signal):
                with self._order_queue_lock:
                    self._order_queue.append(signal)
                self.execute_orders()

        except Exception as e:
            self.log_updated.emit(f"处理交易信号失败: {str(e)}")

    @staticmethod
    def _signal_field(signal, *names):
        for _n in names:
            _v = signal.get(_n) if isinstance(signal, dict) else getattr(signal, _n, None)
            if _v is not None:
                return _v
        return None

    def check_risk(self, signal) -> bool:
        """风险控制检查。平仓类信号永不被敞口门拦截(防重仓锁死亏损仓);
        开仓按现有市值+信号金额计敞口。"""
        try:
            if not self._trading_service:
                self.log_updated.emit("风险检查失败: 交易服务不可用")
                return False
            from core.quant_rules import is_closing_order
            _side = self._signal_field(signal, 'side', 'signal_type', 'type', 'action', 'direction')
            if is_closing_order(_side):
                return True

            # 获取当前风险状态:组合未知/资产非正一律 fail-closed,
            # 查询故障不得当作风险通过
            portfolio = self._trading_service.get_portfolio()
            if portfolio is None or getattr(self._trading_service, 'last_query_error', None):
                self.log_updated.emit("风险检查失败: 组合状态未知,拒绝信号")
                return False
            total_assets = portfolio.total_assets
            market_value = portfolio.market_value
            try:
                total_assets_f = float(total_assets)
                market_value_f = float(market_value)
            except (TypeError, ValueError):
                self.log_updated.emit("风险检查失败: 资产数值无效,拒绝信号")
                return False
            import math
            if not math.isfinite(total_assets_f) or total_assets_f <= 0 \
                    or not math.isfinite(market_value_f) or market_value_f < 0:
                self.log_updated.emit("风险检查失败: 总资产非正或市值无效,拒绝信号")
                return False
            # 开仓信号自身金额计入敞口:79%时任意大买单不得放行
            _qty = self._signal_field(signal, 'quantity', 'volume', 'amount', 'shares')
            _px = self._signal_field(signal, 'price', 'limit_price')
            _sig_value = 0.0
            if isinstance(_qty, (int, float)) and not isinstance(_qty, bool) \
                    and isinstance(_px, (int, float)) and not isinstance(_px, bool) \
                    and math.isfinite(_qty) and math.isfinite(_px) and _qty > 0 and _px > 0:
                _sig_value = float(_qty) * float(_px)
            exposure = (market_value_f + _sig_value) / total_assets_f
            if exposure > 0.8:
                self.log_updated.emit("风险警告: 仓位超过80%")
                self.risk_updated.emit({
                    'type': 'high_exposure',
                    'exposure': exposure,
                    'message': '仓位超过80%'
                })
                return False
            return True

        except Exception as e:
            self.log_updated.emit(f"风险检查失败: {str(e)}")
            return False

    def execute_orders(self):
        """执行订单"""
        while True:
            with self._order_queue_lock:
                if not self._order_queue:
                    break
                order = self._order_queue.popleft()
            try:
                if not self._trading_service:
                    self.log_updated.emit("执行订单失败: 交易服务不可用")
                    continue

                # 使用交易服务执行订单
                if hasattr(self._trading_service, 'execute_signal'):
                    result = self._trading_service.execute_signal(order)
                    if result:
                        self.signal_updated.emit({'type': 'order', 'data': result})
                        self.log_updated.emit(f"订单执行成功: {order}")
                    else:
                        self.log_updated.emit(f"订单执行失败: {order}")
                else:
                    self.log_updated.emit("交易服务不支持信号执行")

            except Exception as e:
                self.log_updated.emit(f"订单执行失败: {str(e)}")

    def handle_log(self, message):
        """处理日志消息"""
        # 转发日志消息
        self.log_updated.emit(message)

    def run_backtest(self, params):
        """运行回测（重构版）"""
        try:
            # 添加参数验证
            if not validate_backtest_params(params):
                raise ValueError("无效的回测参数")

            if not self._trading_service:
                raise ValueError("交易服务不可用")

            # 使用交易服务的回测功能
            if hasattr(self._trading_service, 'run_backtest'):
                results = self._trading_service.run_backtest(params)
            else:
                # 降级到直接使用 UnifiedBacktestEngine
                try:
                    from backtest.unified_backtest_engine import UnifiedBacktestEngine, BacktestLevel
                    
                    stock_code = params.get('stock')
                    start_date = params.get('start_date')
                    end_date = params.get('end_date')
                    initial_cash = params.get('initial_cash', 100000)
                    commission_rate = params.get('commission_rate', 0.001)
                    slippage = params.get('slippage', 0.001)
                    
                    kdata = None
                    if self._unified_data_manager:
                        kdata = self._unified_data_manager.get_kdata(
                            stock_code,
                            start_date=start_date,
                            end_date=end_date
                        )
                    
                    if kdata is not None and not kdata.empty:
                        _sig = params.get('signal_series')
                        if _sig is None:
                            raise ValueError("降级回测缺策略信号,拒绝以全零信号冒充")
                        signal_data = kdata.copy()
                        signal_data['signal'] = _sig
                        
                        engine = UnifiedBacktestEngine(backtest_level=BacktestLevel.PROFESSIONAL)
                        backtest_result = engine.run_backtest(
                            data=signal_data,
                            initial_capital=initial_cash,
                            commission_pct=commission_rate,
                            slippage_pct=slippage
                        )
                        
                        if hasattr(backtest_result, 'to_dict'):
                            backtest_dict = backtest_result.to_dict('index')
                        else:
                            backtest_dict = backtest_result
                        
                        _trades = backtest_dict.get('trades') if isinstance(backtest_dict,dict) else None
                        _perf = backtest_dict.get('performance') if isinstance(backtest_dict,dict) else None
                        if _trades is None or not isinstance(_perf,dict):
                            raise ValueError("回测引擎结果缺trades/performance,拒绝编造")
                        results = {'backtest_result': backtest_dict,'trades': _trades,
                            'positions': backtest_dict.get('positions',[]),'performance': _perf,
                            'degraded': True,'degraded_reason': 'fallback_engine'}
                    else:
                        raise ValueError("无法获取K线数据")
                except ImportError:
                    # 如果 UnifiedBacktestEngine 不可用，使用简化结果
                    if not self._unified_data_manager:
                        raise ValueError("数据管理器不可用")

                    kdata = self._unified_data_manager.get_kdata(
                        stock_code,
                        start_date=start_date,
                        end_date=end_date
                    )

                    if kdata is None or (hasattr(kdata, 'empty') and kdata.empty):
                        raise ValueError("无法获取K线数据")

                    raise ValueError("UnifiedBacktestEngine不可用,拒绝编造回测结果")

            # 检查结果是否为None
            if results is None:
                self.log_updated.emit("回测没有产生有效结果")
                return None

            # 添加风险指标计算
            try:
                if 'risk_metrics' not in results:
                    results['risk_metrics'] = self.calculate_risk_metrics(results)
            except Exception as e:
                self.log_updated.emit(f"计算风险指标失败: {str(e)}")
                results['risk_metrics'] = {}

            # 将回测结果添加到回测结果管理器
            if results and isinstance(results, dict):
                # 构建回测结果对象
                stock_code = params.get('stock', '')
                stock_name = params.get('stock_name', '')
                strategy_name = params.get('strategy_name', '未知策略')
                
                backtest_result = BacktestResult(
                    stock_code=stock_code,
                    stock_name=stock_name,
                    strategy_name=strategy_name,
                    backtest_time=time.time(),
                    backtest_results=results,
                    trades=results.get('trades', []),
                    duration=results.get('duration', 0),
                    is_professional=not results.get('degraded', False)
                )
                
                # 添加到回测结果管理器
                self._backtest_result_manager.add_result(backtest_result)

            # 发送信号更新UI
            self.backtest_updated.emit(results)
            self.signal_updated.emit({'type': 'backtest_complete', 'data': results})

            return results

        except Exception as e:
            error_msg = f"回测失败: {str(e)}"
            self.log_updated.emit(error_msg)
            return None

    def calculate_risk_metrics(self, results):
        """计算风险指标"""
        try:
            if not results or 'performance' not in results:
                # 无数据不以回撤0/VaR0冒充零风险
                return {'max_drawdown': None, 'sharpe_ratio': None,
                        'var_95': None, 'assessed': False}

            performance = results.get('performance', {})

            return {
                'max_drawdown': performance.get('max_drawdown'),
                'sharpe_ratio': performance.get('sharpe_ratio'),
                'var_95': performance.get('var'),
                'assessed': all(performance.get(k) is not None
                                for k in ('max_drawdown', 'sharpe_ratio', 'var')),
            }

        except Exception as e:
            self.log_updated.emit(f"计算风险指标失败: {str(e)}")
            return {'max_drawdown': None, 'sharpe_ratio': None,
                    'var_95': None, 'assessed': False, 'error': str(e)}

    def get_current_positions(self):
        """获取当前持仓"""
        try:
            if self._trading_service and hasattr(self._trading_service, 'get_portfolio'):
                portfolio = self._trading_service.get_portfolio()
                return portfolio.positions if portfolio else None
            elif self._trading_engine and hasattr(self._trading_engine, 'get_all_positions'):
                return self._trading_engine.get_all_positions()
            else:
                return None  # 无服务=持仓未知, 与真空仓区分

        except Exception as e:
            self.log_updated.emit(f"获取持仓失败: {str(e)}")
            return None

    def get_trading_statistics(self):
        """获取交易统计"""
        try:
            if self._trading_service and hasattr(self._trading_service, 'get_portfolio'):
                portfolio = self._trading_service.get_portfolio()
                if portfolio:
                    return {
                        'total_assets': portfolio.total_assets,
                        'available_cash': portfolio.available_cash,
                        'market_value': portfolio.market_value,
                        'total_profit_loss': portfolio.total_profit_loss,
                        'total_profit_loss_pct': portfolio.total_profit_loss_pct,
                        'trade_count': len(portfolio.trade_history)
                    }
            self.last_statistics_error = 'portfolio_unavailable'
            return {'error': 'portfolio_unavailable', 'assessed': False}

        except Exception as e:
            self.log_updated.emit(f"获取交易统计失败: {str(e)}")
            self.last_statistics_error = str(e)
            return {'error': str(e), 'assessed': False}

def validate_backtest_params(params):
    """验证回测参数"""
    required_fields = ['stock']

    # 检查必填字段
    for field in required_fields:
        if field not in params:
            return False

    # 验证股票代码
    if not params['stock'] or not isinstance(params['stock'], str):
        return False

    return True
