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
        self._disposed = False
        self._dead_letter = []
        self.last_execute_results = []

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

            if self.__dict__.get('_disposed',False):
                raise RuntimeError('controller_disposed')
            if not self._trading_service:
                raise RuntimeError('trading_service_missing: 无服务拒绝假初始化')
            if self._trading_service:
                if hasattr(self._trading_service, 'initialize'):
                    _r = self._trading_service.initialize()
                    from core.bool_parsing import strict_bool as _sb
                    if _r is not None and not _sb(_r):
                        raise RuntimeError('trading_service_initialize_failed')
                    if _r is None:
                        self.last_initialize_degraded = 'initialize_returned_none_unverified'

            self.log_updated.emit("交易控制器初始化完成")

        except Exception as e:
            logger.error(f"Failed to initialize trading controller: {str(e)}")
            self.log_updated.emit(f"交易控制器初始化失败: {str(e)}")
            raise

    def cleanup(self):
        """Clean up resources"""
        self._disposed = True
        with self._order_queue_lock:
            self._order_queue.clear()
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
        if self.__dict__.get('_disposed',False):
            self.log_updated.emit("处理交易信号失败: 控制器已清理")
            return False
        try:
            if self.check_risk(signal):
                with self._order_queue_lock:
                    if len(self._order_queue) >= 1000:
                        self.log_updated.emit("处理交易信号失败: 订单队列已满,显式拒绝")
                        return False
                    self._order_queue.append(signal)
                _res = self.execute_orders()
                from core.bool_parsing import strict_bool as _sb3
                return bool(_res) and all(
                    isinstance(_r, dict) and _sb3(_r.get('success')) for _r in _res)
            return False

        except Exception as e:
            self.log_updated.emit(f"处理交易信号失败: {str(e)}")

    @staticmethod
    def _signal_field(signal, *names):
        for _n in names:
            _v = signal.get(_n) if isinstance(signal, dict) else getattr(signal, _n, None)
            if _v is not None:
                return _v
        return None

    _DIRECTION_CLASSES = {
        'buy': 'long_open', 'long': 'long_open', 'open_long': 'long_open',
        'buy_open': 'long_open', 'buy_to_open': 'long_open',
        'short': 'short_open', 'sell_short': 'short_open',
        'open_short': 'short_open', 'short_open': 'short_open',
        'sell_to_open': 'short_open',
        'sell': 'close_long', 'close_long': 'close_long',
        'sell_close': 'close_long', 'sell_to_close': 'close_long',
        'cover': 'close_short', 'close_short': 'close_short',
        'buy_close': 'close_short', 'buy_to_close': 'close_short',
        'buy_to_cover': 'close_short',
        'close': 'close_any', 'reduce': 'close_any', 'exit': 'close_any',
        'flat': 'close_any', 'open': 'open_any',
        'hold': 'hold', 'neutral': 'hold', 'none': 'hold',
        'strong_buy': 'long_open', 'weak_buy': 'long_open',
        'strong_sell': 'close_long', 'weak_sell': 'close_long',
        'bullish': 'long_open', 'bearish': 'negative',
        '买入': 'long_open', '做多': 'long_open', '开多': 'long_open',
        '卖出': 'close_long', '平多': 'close_long',
        '做空': 'short_open', '开空': 'short_open', '平空': 'close_short',
        '平仓': 'close_any', '开仓': 'open_any',
    }
    # type 字段的非方向取值(订单类型等)不参与方向互核
    _NON_DIRECTION_VALUES = frozenset({
        'limit', 'market', 'stop', 'stop_limit', 'order', 'signal',
        'trade', 'submit', 'cancel', 'modify'})

    @classmethod
    def _direction_class(cls, value):
        _v = getattr(value, 'value', value)
        if isinstance(_v, bool):
            return None
        if isinstance(_v, (int, float)):
            if _v == 1:
                return 'long_open'
            if _v == -1:
                return 'negative'
            if _v == 0:
                return 'hold'
            return None
        return cls._DIRECTION_CLASSES.get(str(_v).strip().lower())

    @classmethod
    def _resolve_direction(cls, signal):
        """方向别名全互核:side/signal_type/type/action/direction 同时存在
        须一致,冲突返回 (None, True) 拒绝——平仓别名不得绕风险门。
        返回 (canonical_side_for_closing_check, conflict)。"""
        _present = []
        for _n in ('side', 'signal_type', 'type', 'action', 'direction'):
            _v = signal.get(_n) if isinstance(signal, dict) else getattr(signal, _n, None)
            if _v is None or (isinstance(_v, str) and not _v.strip()):
                continue
            if isinstance(_v, str) and _v.strip().lower() in cls._NON_DIRECTION_VALUES:
                continue
            _present.append((_n, _v, cls._direction_class(_v)))
        if not _present:
            return None, False
        if len(_present) > 1 and any(_c is None for _, _, _c in _present):
            return None, True  # 未知别名与已知方向无法互核
        _classes = {_c for _, _, _c in _present if _c is not None}
        if len(_classes) > 1:
            _compat = (
                _classes <= {'close_any', 'close_long'}
                or _classes <= {'close_any', 'close_short'}
                or _classes <= {'open_any', 'long_open'}
                or _classes <= {'open_any', 'short_open'}
                or _classes <= {'negative', 'short_open'}
                or _classes <= {'negative', 'close_long'}
                or _classes <= {'negative', 'close_any'})
            if not _compat:
                return None, True
        _cls = next(iter(_classes)) if _classes else None
        if _cls in ('close_long', 'close_short', 'close_any'):
            return 'sell', False
        if _cls == 'negative' and len(_present) == 1:
            return _present[0][1], False  # 单 -1 保持既有非平仓口径
        if _cls == 'negative':
            # 与 short/close 别名一致时以别名类为准
            _others = _classes - {'negative'}
            return ('sell' if _others & {'close_long', 'close_any'} else 'short'), False
        return _present[0][1], False

    def check_risk(self, signal) -> bool:
        """风险控制检查。平仓类信号永不被敞口门拦截(防重仓锁死亏损仓);
        开仓按现有市值+信号金额计敞口。"""
        try:
            from core.quant_rules import is_closing_order
            if self.__dict__.get('_disposed',False):
                return False
            _side, _dir_conflict = self._resolve_direction(signal)
            if _dir_conflict:
                self.last_risk_conflict = 'direction_alias_conflict'
                self.log_updated.emit("风险检查失败: 方向别名冲突,拒绝信号")
                return False
            if is_closing_order(_side):
                return True
            if not self._trading_service:
                self.log_updated.emit("风险检查失败: 交易服务不可用")
                return False

            # 获取当前风险状态:组合未知/资产非正一律 fail-closed,
            # 查询故障不得当作风险通过
            portfolio = self._trading_service.get_portfolio()
            if portfolio is None or getattr(self._trading_service, 'last_query_error', None):
                self.log_updated.emit("风险检查失败: 组合状态未知,拒绝信号")
                return False
            total_assets = portfolio.total_assets
            market_value = portfolio.market_value
            # 严格数值:bool/字符串 float 强转不得冒充资产(True=1 元总资产、
            # '100000' 字符串资产均属上游类型故障,fail-closed)
            if any(isinstance(_v, bool) or type(_v).__name__ == 'bool_'
                   or not isinstance(_v, (int, float))
                   for _v in (total_assets, market_value)):
                self.log_updated.emit("风险检查失败: 资产数值类型无效,拒绝信号")
                return False
            total_assets_f = float(total_assets)
            market_value_f = float(market_value)
            import math
            if not math.isfinite(total_assets_f) or total_assets_f <= 0 \
                    or not math.isfinite(market_value_f) or market_value_f < 0:
                self.log_updated.emit("风险检查失败: 总资产非正或市值无效,拒绝信号")
                return False
            # 开仓信号自身金额计入敞口:79%时任意大买单不得放行。
            # 别名全互核:quantity/volume/amount/shares 与 price/limit_price
            # 同时出现须一致,只取首值会被小别名掩盖大单绕 80% 门
            def _alias_value(names):
                _vals = []
                for _n in names:
                    _v = signal.get(_n) if isinstance(signal, dict) \
                        else getattr(signal, _n, None)
                    if _v is not None:
                        _vals.append(_v)
                if not _vals:
                    return None
                if any(isinstance(_v, bool) or type(_v).__name__ == 'bool_'
                       or not isinstance(_v, (int, float))
                       or not math.isfinite(_v) or _v <= 0 for _v in _vals):
                    return None
                _f = [float(_v) for _v in _vals]
                if max(_f) > min(_f) * (1 + 1e-9) + 1e-12:
                    return None  # 别名冲突拒绝,不取首值/最小值
                return _f[0]
            _qty = _alias_value(('quantity', 'volume', 'amount', 'shares'))
            _px = _alias_value(('price', 'limit_price'))
            if _qty is None or _px is None:
                self.log_updated.emit("风险检查失败: 开仓数量/价格未知或别名冲突,拒绝信号")
                return False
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
        """执行订单,返回逐单结果;失败单进死信不静默丢失"""
        _results = []
        self.last_execute_results = _results
        if self.__dict__.get('_disposed',False):
            return _results
        if not self._trading_service:
            self.log_updated.emit("执行订单失败: 交易服务不可用,订单保留队列")
            return _results
        while True:
            with self._order_queue_lock:
                if not self._order_queue:
                    break
                order = self._order_queue.popleft()
            try:

                # 使用交易服务执行订单
                if hasattr(self._trading_service, 'execute_signal'):
                    result = self._trading_service.execute_signal(order)
                    # 统一 receipt_ok 全标记互核:degraded/partial/error_code/
                    # assessed=False/persist_pending/status pending|unknown|
                    # partial 与 success=True 并存一律不记成功。
                    # submitted/simulated/filled 为本链路正向状态,归一后
                    # 仍与 success/负向标记互核(success=False+filled 冲突拒绝)
                    from core.bool_parsing import receipt_ok as _rok_tc, \
                        mapping_markers_bad as _mmb_tc
                    if isinstance(result, dict):
                        _receipt = dict(result)
                    elif result is True or result is False or result is None \
                            or isinstance(result, (str, int, float)):
                        _receipt = result
                    else:
                        _receipt = {}
                        for _k in ('success', 'ok', 'status', 'degraded',
                                   'partial', 'error', 'errors', 'error_code',
                                   'error_message', 'failed', 'stale',
                                   'assessed', 'persist_pending',
                                   'persist_failed', 'identity_conflict',
                                   'reconciliation_required', 'cancel_confirmed',
                                   'complete', 'is_degraded'):
                            if hasattr(result, _k):
                                _receipt[_k] = getattr(result, _k)
                        if not _receipt:
                            _receipt = result
                    if isinstance(_receipt, dict):
                        _st = _receipt.get('status')
                        _stv = getattr(_st, 'value', _st)
                        if isinstance(_stv, str) and _stv.strip().lower() in (
                                'submitted', 'simulated', 'filled'):
                            _receipt['status'] = 'success'
                        _details = _receipt.get('details')
                        _detail_bad = isinstance(_details, dict) \
                            and _mmb_tc(_details)
                        if 'details' in _receipt and _details is not None \
                                and not isinstance(_details, dict):
                            _detail_bad = True
                    else:
                        _detail_bad = False
                    _ok = _rok_tc(_receipt) and not _detail_bad
                    if not _ok and isinstance(result, (dict,)) or (
                            not _ok and hasattr(result, 'status')):
                        self.last_execute_conflict = (
                            f'receipt_not_ok:{result!r}'[:200])
                    if _ok:
                        self.signal_updated.emit({'type': 'order', 'data': result})
                        self.log_updated.emit(f"订单执行成功: {order}")
                        _results.append({'order': order, 'success': True, 'result': result})
                    else:
                        self.log_updated.emit(f"订单执行失败: {order}")
                        self._dead_letter.append({'order': order, 'error': 'execute_failed', 'result': result})
                        _results.append({'order': order, 'success': False, 'result': result})
                else:
                    self.log_updated.emit("交易服务不支持信号执行")
                    self._dead_letter.append({'order': order, 'error': 'unsupported'})
                    _results.append({'order': order, 'success': False, 'error': 'unsupported'})

            except Exception as e:
                self.log_updated.emit(f"订单执行失败: {str(e)}")
                self._dead_letter.append({'order': order, 'error': str(e)})
                _results.append({'order': order, 'success': False, 'error': str(e)})
        if len(self._dead_letter) > 1000:
            del self._dead_letter[:-1000]
        return _results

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
            if not isinstance(results, dict):
                self.log_updated.emit("回测结果形态非法")
                return None
            if results:
                stock_code = params.get('stock', '')
                stock_name = params.get('stock_name', '')
                strategy_name = params.get('strategy_name', '未知策略')
                _is_prof = self._backtest_is_professional(results)
                if not _is_prof:
                    # 负向标记/未评估结果不得冒充专业回测完成:
                    # 标 degraded 供下游识别(事件仍发,UI 契约不变)
                    results['degraded'] = True
                    results.setdefault(
                        'degraded_reason',
                        'backtest_result_markers_bad_or_unassessed')
                _trades13 = results.get('trades', [])
                if not isinstance(_trades13, list):
                    _trades13 = []; results['degraded'] = True; _is_prof = False
                _dur13 = results.get('duration', 0)
                if isinstance(_dur13, bool) or not isinstance(_dur13, (int, float)) \
                        or _dur13 != _dur13 or abs(_dur13) == float('inf') or _dur13 < 0:
                    _dur13 = 0; results['degraded'] = True; _is_prof = False
                backtest_result = BacktestResult(
                    stock_code=stock_code,
                    stock_name=stock_name if isinstance(stock_name, str) else '',
                    strategy_name=strategy_name,
                    backtest_time=time.time(),
                    backtest_results=results,
                    trades=_trades13,
                    duration=_dur13,
                    is_professional=_is_prof
                )
                if self._backtest_result_manager is not None:
                    _add_receipt = self._backtest_result_manager.add_result(backtest_result)
                    if not __import__('core.bool_parsing', fromlist=['receipt_ok']).receipt_ok(_add_receipt):
                        results['persist_failed'] = True
                        results['degraded'] = True
                        self.log_updated.emit("回测结果落盘失败")
                        self.backtest_updated.emit(results)
                        self.signal_updated.emit(
                            {'type': 'backtest_persist_failed', 'data': results})
                        return results
                else:
                    results['persist_skipped'] = True
            self.backtest_updated.emit(results)
            self.signal_updated.emit({'type': 'backtest_complete', 'data': results})

            return results

        except Exception as e:
            error_msg = f"回测失败: {str(e)}"
            self.log_updated.emit(error_msg)
            return None

    @staticmethod
    def _backtest_is_professional(results) -> bool:
        """专业回测判定(迭代212):顶层与 performance/risk_metrics/
        backtest_result 嵌套的 success=False/assessed=False/partial/
        degraded/status=failed/error 等负向标记任一命中即非专业,
        不得只看 error/degraded 两键冒充。risk_metrics 已算出时
        assessed 须 strict 真。"""
        if not isinstance(results, dict) or not results:
            return False
        from core.bool_parsing import (
            markers_bad, strict_bool, is_valid_bool_value)
        _ok_statuses = ('ok', 'success', 'succeeded', 'done', 'completed',
                        'complete', 'ready', 'active', 'healthy',
                        'finished', 'passed', 'pass')

        def _bad(_d):
            if markers_bad(_d.get, lambda _k: _k in _d):
                return True
            for _k in ('success', 'ok'):
                if _k in _d and (not is_valid_bool_value(_d.get(_k))
                                 or not strict_bool(_d.get(_k))):
                    return True
            if 'status' in _d:
                _v = getattr(_d.get('status'), 'value', _d.get('status'))
                if not isinstance(_v, str) or _v.strip().lower() \
                        not in _ok_statuses:
                    return True
            return False

        if _bad(results):
            return False
        for _sub_key in ('performance', 'risk_metrics', 'backtest_result'):
            _sub = results.get(_sub_key)
            if isinstance(_sub, dict) and _bad(_sub):
                return False
        _rm = results.get('risk_metrics')
        if isinstance(_rm, dict) and 'assessed' in _rm:
            if not is_valid_bool_value(_rm.get('assessed')) \
                    or not strict_bool(_rm.get('assessed')):
                return False
        return True

    def calculate_risk_metrics(self, results):
        """计算风险指标"""
        try:
            if not results or 'performance' not in results:
                # 无数据不以回撤0/VaR0冒充零风险
                return {'max_drawdown': None, 'sharpe_ratio': None,
                        'var_95': None, 'assessed': False}

            performance = results.get('performance', {})
            if not isinstance(performance, dict):
                return {'max_drawdown': None, 'sharpe_ratio': None,
                        'var_95': None, 'assessed': False}

            # 统一引擎键名var_95(旧读'var'恒None假未评估)。
            # 值域门(迭代212):max_drawdown 为正分数∈[0,1]、
            # |sharpe|<=100、|var_95|<=1(VaR 符号口径不变,负值
            # 小幅合法);越界=指标不可信判未评估,不冒充已评估。
            # performance 自带负向标记同样未评估。
            import math as _m_rm
            from core.bool_parsing import markers_bad as _mb_rm
            _ranges = {'max_drawdown': (0.0, 1.0),
                       'sharpe_ratio': (-100.0, 100.0),
                       'var_95': (-1.0, 1.0)}
            _assessed = not _mb_rm(performance.get,
                                   lambda _k: _k in performance)
            for _k, (_lo, _hi) in _ranges.items():
                _v = performance.get(_k)
                if isinstance(_v, bool) \
                        or not isinstance(_v, (int, float)) \
                        or not _m_rm.isfinite(float(_v)) \
                        or not (_lo <= float(_v) <= _hi):
                    _assessed = False
            return {
                'max_drawdown': performance.get('max_drawdown'),
                'sharpe_ratio': performance.get('sharpe_ratio'),
                'var_95': performance.get('var_95'),
                'assessed': _assessed,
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
