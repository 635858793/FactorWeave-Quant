#!/usr/bin/env python3
"""
策略执行引擎

提供高性能的策略执行、缓存管理和结果存储功能
集成数据库存储，使用系统统一组件
"""

from core.bool_parsing import strict_bool
import inspect
import json
import os
import time
import hashlib
import threading
from enum import Enum
from typing import Dict, List, Optional, Any, Union, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
import pandas as pd
import numpy as np
from loguru import logger

# 使用系统统一组件
from core.system_adapters import get_config, get_performance_monitor
from .base_strategy import BaseStrategy, StrategySignal
from .strategy_registry import get_strategy_registry, StrategyRegistry
from .strategy_factory import get_strategy_factory, StrategyFactory
from core.performance import measure_performance

class StrategyEngine:
    """策略执行引擎"""

    def __init__(self, registry: StrategyRegistry = None, max_workers: int = None, cache_size: int = 1000, cache_ttl: int = 3600):
        """
        初始化策略执行引擎

        Args:
            registry: 策略注册器（可选，如果不提供则使用全局单例）
            max_workers: 最大工作线程数
            cache_size: 缓存大小（已弃用，使用统一缓存）
            cache_ttl: 缓存过期时间（已弃用，使用统一缓存）
        """
        self.logger = logger.bind(module=__name__)
        self.config = get_config()
        self.performance_monitor = get_performance_monitor()
        
        if registry is None:
            self.registry = get_strategy_registry()
        else:
            self.registry = registry
        # 实例绑定的 factory:注入的 registry 必须真被 execute/可用列表/
        # 实例获取/热更新使用,不得回落全局单例串绑其他注册表。
        self._bound_factory = StrategyFactory(self.registry)
        self._bound_factory_registry = self.registry

        self.database_service = None
        self._database_service_initialized = False

        engine_config = self.config.get('strategy_engine', {})
        _mw = max_workers if max_workers is not None else engine_config.get('max_workers', 4)
        if isinstance(_mw, bool) or not isinstance(_mw, int) or not (1 <= _mw <= 64):
            raise ValueError(f"max_workers须为1..64正整数: {_mw!r}")
        self.max_workers = _mw
        self._shutdown = False

        self._unified_cache_adapter = self._get_unified_cache_adapter()
        
        if self._unified_cache_adapter is not None:
            self.cache = self._unified_cache_adapter
            self.logger.info("使用统一缓存服务")
        else:
            from core.adapters.legacy_cache_adapter import StrategyCacheAdapter
            from core.services.cache_service import CacheService
            _fallback_cache = CacheService()
            _fallback_cache.initialize()
            self.cache = StrategyCacheAdapter(_fallback_cache, "strategy_fallback")
            self.logger.warning("统一缓存服务不可用，使用回退缓存")

        self.executor = ThreadPoolExecutor(max_workers=self.max_workers)

        self._execution_stats = {
            'total_executions': 0,
            'successful_executions': 0,
            'failed_executions': 0,
            'total_execution_time': 0.0,
            'cache_hits': 0,
            'cache_misses': 0
        }
        self._stats_lock = threading.Lock()
        self._strategy_update_lock = threading.RLock()

        # 热更新参数覆盖表：factory 每次 execute 都新建默认参数实例，
        # 不在此保存并在执行前重放，热更新会被静默丢弃
        self._strategy_params_override: Dict[str, Dict[str, Any]] = {}
        self._code_fingerprint_cache: Dict[str, Tuple[int, int, str]] = {}
        self._auto_submit_orders = strict_bool(engine_config.get('auto_submit_orders', False))
        self._auto_submit_max_age_seconds = engine_config.get('auto_submit_max_age_seconds', 4 * 86400)
        from collections import OrderedDict as _OD
        self._submitted_signal_keys = _OD()  # auto_submit 去重指纹(有序, LRU淘汰最旧不全清)
        self._submitted_keys_lock = threading.Lock()  # 检查-预留原子化防并行双下单
        self._shutdown = False
        self._strategy_name = engine_config.get('strategy_name', 'default')

        self.logger.info(f"策略执行引擎初始化完成: max_workers={self.max_workers}")

    def _factory(self):
        """实例绑定 factory;registry 被替换时重绑,不走全局单例。"""
        if getattr(self, '_bound_factory_registry', None) is not self.registry:
            self._bound_factory = StrategyFactory(self.registry)
            self._bound_factory_registry = self.registry
        return self._bound_factory

    def _get_unified_cache_adapter(self):
        """获取统一缓存适配器"""
        try:
            from core.services.unified_cache_provider import get_strategy_cache
            return get_strategy_cache()
        except ImportError:
            self.logger.debug("统一缓存服务不可用，使用本地缓存")
            return None

    def _ensure_database_service(self):
        """确保DatabaseService已初始化"""
        if self._database_service_initialized:
            return
            
        try:
            from core.containers.service_container import get_service_container
            from core.services.database_service import DatabaseService
            container = get_service_container()
            self.database_service = container.resolve(DatabaseService)
            if self.database_service is not None:
                self._database_service_initialized = True
                self.logger.info("成功获取DatabaseService")
        except Exception as e:
            self.logger.warning(f"无法获取DatabaseService: {e}")
            self.database_service = None

    @staticmethod
    def _attrs_degraded(data):
        """data.attrs 降级披露:degraded/partial/stale/error/error_code/
        complete=False/status异常/dropped_rows>0 任一命中返原因串。
        降级数据算出的信号不得报 success/入正缓存(与 last_degraded 同口径)。"""
        _attrs = getattr(data, 'attrs', None)
        if not isinstance(_attrs, dict) or not _attrs:
            return None
        _reasons = []
        try:
            from core.cache_freshness import attrs_cacheable as _ac
            if not _ac(_attrs):
                _reasons.append('attrs_not_cacheable')
        except Exception:
            _reasons.append('attrs_unverifiable')
        for _k in ('degraded', 'partial', 'stale', 'is_degraded', '_degraded',
                   'error', 'errors', 'error_code', 'dropped_rows',
                   'dropped_bad_rows', 'failed', 'assessed',
                   'persist_pending', 'identity_conflict',
                   'reconciliation_required', 'success'):
            if _k in _attrs:
                _v = _attrs.get(_k)
                from core.bool_parsing import _negative_marker_bad as _nmb
                if _nmb(_v):
                    _reasons.append(f'{_k}={_v!r}')
        return ';'.join(dict.fromkeys(_reasons)) or None

    @staticmethod
    def _data_window(data):
        """数据时间窗 (lo,hi) naive Timestamp;无时间轴返 (None,None)。"""
        try:
            for _c in ('date', 'trade_date', 'datetime', 'timestamp'):
                if _c in data.columns:
                    _ts = pd.to_datetime(data[_c], errors='coerce')
                    if _ts.notna().any():
                        _lo, _hi = _ts.min(), _ts.max()
                        if getattr(_lo, 'tzinfo', None) is not None:
                            _lo = _lo.tz_localize(None)
                            _hi = _hi.tz_localize(None)
                        return _lo, _hi
                    return None, None
            if isinstance(data.index, pd.DatetimeIndex) and len(data.index):
                _lo, _hi = data.index.min(), data.index.max()
                if getattr(_lo, 'tzinfo', None) is not None:
                    _lo = _lo.tz_localize(None)
                    _hi = _hi.tz_localize(None)
                return _lo, _hi
        except Exception:
            return None, None
        return None, None

    @staticmethod
    def _signals_valid(signals, strategy_name, data=None) -> bool:
        """交付/入缓存前逐项校验:须 list[StrategySignal](鸭子 dict
        不得计 success)、复验 __post_init__、策略身份一致、metadata
        无失败标记、信号标的身份必填且合法互核(iter216:无身份信号
        不得 success/入正缓存)、同时间戳同标的冲突/重复信号拒绝;
        给 data 时信号身份须与数据身份一致且时间落在数据窗内
        (陈旧信号不得冒充本窗信号)。空表合法(真无信号)。"""
        try:
            if not isinstance(signals, list) or len(signals) > 100000:
                return False
            from core.bool_parsing import markers_bad as _mb_sv
            from core.symbol_identity import (
                is_valid_identity_value as _iiv_sv,
                identity_conflict as _ic_sv, canonical_key as _ck_sv)
            _data_ident = None
            _lo = _hi = None
            if data is not None:
                from .base_strategy import data_identity_value as _div
                _data_ident = _div(data)
                if signals and _data_ident is None:
                    return False
                _lo, _hi = StrategyEngine._data_window(data)
                if signals and _lo is None:
                    return False
            _seen = {}
            for _sig in signals:
                if not isinstance(_sig, StrategySignal):
                    return False
                _sig.__post_init__()
                if str(getattr(_sig, 'strategy_name', '')) != str(strategy_name):
                    return False
                _md = getattr(_sig, 'metadata', None)
                if not isinstance(_md, dict):
                    return False
                if _mb_sv(_md.get, lambda _k: _k in _md):
                    return False
                for _k in ('success', 'ok'):
                    if _k in _md:
                        from core.bool_parsing import strict_bool as _sb_sv, \
                            is_valid_bool_value as _ivb_sv
                        if not _ivb_sv(_md.get(_k)) or not _sb_sv(_md.get(_k)):
                            return False
                # 信号身份必填:metadata 至少一身份键,全键合法且互核,
                # 与数据身份(若给)一致;True/'true' 不得冒充标的
                _md_ids = [_md[_k] for _k in ('symbol', 'code', 'stock_code', 'ts_code')
                           if _md.get(_k) is not None]
                if not _md_ids:
                    return False
                if any(not _iiv_sv(_v) for _v in _md_ids) or _ic_sv(_md_ids):
                    return False
                if _data_ident is not None and _ic_sv(_md_ids + [_data_ident]):
                    return False
                _t = getattr(_sig, 'timestamp', None)
                if not isinstance(_t, datetime):
                    return False
                # 墙钟日期口径(与 _cached_signals_valid 一致):
                # aware 信号与数据窗同为本地墙钟时日期不移位
                _tn = _t.replace(tzinfo=None)
                if _lo is not None and (_tn.date() > _hi.date()
                                        or _tn.date() < _lo.date()):
                    return False
                # 同戳同标的只许一条:冲突对(BUY/SELL、异价)与 exact
                # 重复都拒绝,不静默取一/双计
                _key = (_tn.isoformat(), _ck_sv(_md_ids[0]))
                if _key in _seen:
                    return False
                _seen[_key] = _sig
            return True
        except Exception:
            return False

    @staticmethod
    def _cached_signals_valid(cached, strategy_name, data) -> bool:
        """缓存须非空 list[StrategySignal],策略身份一致,信号时间在
        数据窗口内(不未来/不早于窗口),metadata 标的与数据身份一致。"""
        try:
            if not isinstance(cached, list) or not cached or len(cached) > 100000:
                return False
            # iter216:与交付同一门——信号身份必填、与数据身份互核、
            # 同戳冲突拒绝、时间窗内;无身份缓存不得命中报 success
            if not StrategyEngine._signals_valid(cached, strategy_name, data):
                return False
            # 数据身份全列互核:任一列无效/多值/跨列冲突即缓存无效,
            # 不得只匹配其中一列放行错票缓存信号
            from core.symbol_identity import is_valid_identity_value as _iiv_se, \
                identity_conflict as _ic_se
            _data_ids = []
            for _c in ('symbol', 'code', 'stock_code', 'ts_code'):
                if _c in data.columns:
                    _raw = list(data[_c])
                    if not _raw or any(not _iiv_se(_v) for _v in _raw):
                        return False
                    _uniq = {str(_v).strip() for _v in _raw}
                    if len(_uniq) != 1:
                        return False
                    _data_ids.extend(_uniq)
            if _data_ids and _ic_se(_data_ids):
                return False
            _lo = _hi = None
            for _c in ('date', 'trade_date', 'datetime', 'timestamp'):
                if _c in data.columns:
                    _ts = pd.to_datetime(data[_c], errors='coerce')
                    if _ts.notna().any():
                        _lo, _hi = _ts.min(), _ts.max()
                    break
            if _lo is None and isinstance(data.index, pd.DatetimeIndex) and len(data.index):
                _lo, _hi = data.index.min(), data.index.max()
            from core.symbol_identity import symbols_match as _sm_se
            for _sig in cached:
                if not isinstance(_sig, StrategySignal):
                    return False
                if str(getattr(_sig, 'strategy_name', '')) != str(strategy_name):
                    return False
                _t = getattr(_sig, 'timestamp', None)
                if not isinstance(_t, datetime):
                    return False
                _tn = _t.replace(tzinfo=None)
                if (_tn - datetime.now()).total_seconds() > 300:
                    return False
                if _hi is not None and (_tn.date() > _hi.date()
                                        or _tn.date() < _lo.date()):
                    return False
                _md = getattr(_sig, 'metadata', None)
                if not isinstance(_md, dict):
                    return False
                from core.bool_parsing import markers_bad as _mb_se
                if _mb_se(_md.get, lambda _k: _k in _md):
                    return False
                _md_ids = [_md[_k] for _k in ('symbol', 'code', 'stock_code', 'ts_code')
                           if _md.get(_k) is not None]
                if _md_ids:
                    if any(not _iiv_se(_v) for _v in _md_ids):
                        return False
                    if _ic_se(_md_ids + _data_ids):
                        return False
            return True
        except Exception:
            return False

    def execute_strategy(self, strategy_name: str, data: pd.DataFrame,
                         use_cache: bool = True, save_to_db: bool = True,
                         params: Optional[Dict[str, Any]] = None) -> Tuple[List[StrategySignal], Dict[str, Any]]:
        """
        执行单个策略

        Args:
            strategy_name: 策略名称
            data: 市场数据
            use_cache: 是否使用缓存
            save_to_db: 是否保存到数据库

        Returns:
            (信号列表, 执行信息)
        """
        start_time = time.time()
        if getattr(self, '_shutdown', False):
            return [], {'strategy_name': strategy_name, 'success': False,
                        'error_message': 'engine_shutdown', 'execution_time': 0.0,
                        'cache_hit': False, 'signals_count': 0}
        execution_info = {
            'strategy_name': strategy_name,
            'start_time': datetime.now(),
            'success': False,
            'error_message': None,
            'execution_time': 0.0,
            'cache_hit': False,
            'signals_count': 0
        }

        try:
            # 缓存键 = 策略名 + 参数规范化哈希 + 代码指纹 + 全量数据哈希。
            # 旧键只有 strategy_name:head/tail 数据哈希，改参数/改代码/
            # 改中间行数据都会误命中旧信号。参数与代码指纹需先有实例，
            # 故实例创建（含热更新覆盖重放）提前到查缓存之前。
            data_hash = self._generate_data_hash(data)
            with self._strategy_update_lock:
                factory = self._factory()
                strategy_instance = factory.create_strategy(strategy_name, register=False)
                if strategy_instance is None:
                    raise ValueError(f"策略不存在或创建失败: {strategy_name}")
                overrides = dict(self._strategy_params_override.get(strategy_name) or {})
                if params:
                    overrides.update(params)  # 本次执行参数优先于热更新覆盖
                if overrides:
                    rejected = self._apply_params(strategy_instance, overrides)
                    if rejected:
                        raise ValueError(f"策略参数被拒绝: {rejected}")
                cache_key = self._generate_cache_key(
                    strategy_name, strategy_instance, data_hash, overrides)

            # auto_submit 有下单副作用: 缓存命中不得跳过待提交信号
            use_cache = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(use_cache)
            save_to_db = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(save_to_db)
            _data_degraded = self._attrs_degraded(data)
            if _data_degraded:
                execution_info['degraded'] = _data_degraded
                execution_info['data_degraded'] = _data_degraded
            # iter216:引擎入口身份门——无身份列/多值/冲突的单标的
            # 数据标的不可核,标 degraded、success=False、不查/不入
            # 正缓存、不交付信号(与 validate_data 同口径端到端堵住)
            from .base_strategy import data_identity_value as _div_eng
            if _div_eng(data) is None:
                execution_info['degraded'] = (
                    (str(_data_degraded) + ';') if _data_degraded else ''
                ) + 'identity_missing_or_conflict'
                execution_info['data_degraded'] = execution_info['degraded']
                execution_info['success'] = False
                execution_info['error_message'] = (
                    'identity_missing_or_conflict: 数据无唯一标的身份列'
                    '(code/symbol/stock_code/ts_code),拒绝交付信号')
                execution_info['signals_count'] = 0
                execution_info['execution_time'] = time.time() - start_time
                self._update_stats('failure', execution_info['execution_time'])
                return [], execution_info
            if use_cache and not self._auto_submit_orders and not _data_degraded:
                cached_result = self.cache.get(cache_key)
                if cached_result is not None and not self._cached_signals_valid(
                        cached_result, strategy_name, data):
                    # 缓存形态/元素/身份/新鲜不合格:删缓存重算,不报 success
                    execution_info['cache_invalid'] = True
                    for _del in ('delete', 'remove', 'invalidate', 'pop'):
                        _fn = getattr(self.cache, _del, None)
                        if callable(_fn):
                            try:
                                _fn(cache_key)
                            except Exception:
                                pass
                            break
                    cached_result = None
                if cached_result is not None:
                    execution_info['cache_hit'] = True
                    execution_info['persisted'] = False
                    execution_info['persist_skipped'] = 'cache_hit' if save_to_db else None
                    execution_info['success'] = True
                    execution_info['signals_count'] = len(cached_result)
                    execution_info['execution_time'] = time.time() - start_time

                    self._update_stats('cache_hit')
                    self.logger.debug(f"缓存命中: {strategy_name}")
                    return __import__('copy').deepcopy(cached_result), execution_info

            # 使用RLock保护执行，防止热更新时的并发读写
            with self._strategy_update_lock:
                # 验证数据
                required_columns = strategy_instance.get_required_columns()
                missing_columns = [
                    col for col in required_columns if col not in data.columns]
                if missing_columns:
                    raise ValueError(f"缺少必需的数据列: {missing_columns}")

                _st=str(getattr(getattr(strategy_instance,'status',None),'value',getattr(strategy_instance,'status',''))).lower()
                if _st in ('inactive','active','paused'):
                    if not strategy_instance._start_with_event():
                        raise ValueError(f"策略启动失败: {strategy_name} status={_st}")
                elif _st not in ('running',):
                    raise ValueError(f"策略状态不允许执行: {strategy_name} status={_st}")
                # 执行策略
                with self.performance_monitor.measure_time(f"strategy_execution_{strategy_name}"):
                    signals = strategy_instance.generate_signals(data.copy(deep=True))

            # 验证信号:逐项校验后才交付/入缓存/落库,error 键信号
            # 不得计 success(鸭子策略返 [{'error':'boom'}] 假成功)
            if not isinstance(signals, list):
                raise ValueError("策略必须返回信号列表")
            if not self._signals_valid(signals, strategy_name, data):
                # 身份缺失/冲突/同戳冲突/窗外:标 degraded,不交付、
                # 不入正缓存,success=False(异常路径保留 degraded)
                execution_info['degraded'] = 'signal_identity_or_conflict_invalid'
                raise ValueError(
                    f"策略信号逐项校验失败拒绝交付"
                    f"(身份缺失/与数据不一致/同戳冲突/时间窗外): "
                    f"{[type(_s).__name__ for _s in signals[:3]]}")

            # 缓存结果 - 传递策略名称用于分组管理
            _parts=[str(_x) for _x in (getattr(strategy_instance,'last_degraded',None),
                                       _data_degraded) if _x]
            _degraded=';'.join(_parts) or None
            if _degraded:
                execution_info['degraded']=_degraded
            if use_cache and signals and not _degraded \
                    and self._cached_signals_valid(signals, strategy_name, data):
                # 空信号不入正缓存(degraded空与真无信号不可区分)
                # 根据策略重要性设置优先级（可根据实际情况调整）
                priority = 5  # 默认优先级
                if strategy_name in ['default_momentum', 'default_reversion']:
                    priority = 8  # 内置策略优先级更高
                
                self.cache.put(cache_key, __import__('copy').deepcopy(signals), strategy_name=strategy_name, priority=priority)

            if use_cache and signals and not _degraded \
                    and not self._cached_signals_valid(signals, strategy_name, data):
                execution_info['cache_skipped_invalid'] = True
            # 更新执行信息
            execution_info['success'] = not bool(_degraded)
            if _degraded:
                execution_info['error_message']=str(_degraded)
            execution_info['signals_count'] = len(signals)
            execution_info['execution_time'] = time.time() - start_time

            # 保存到数据库
            if save_to_db:
                execution_info['persisted'] = False
                try:
                    self._ensure_database_service()
                    if self.database_service:
                        # 获取策略ID
                        all_strategies = self.database_service.list_strategies()
                        if all_strategies is None:
                            execution_info['persist_error'] = 'strategy_list_unavailable'
                            all_strategies = []
                        strategy_id = None
                        for s in all_strategies:
                            if s['name'] == strategy_name:
                                strategy_id = s['id']
                                break

                        if strategy_id:
                            execution_data = {
                                'strategy_id': strategy_id,
                                'execution_time': datetime.now(),
                                'data_hash': data_hash,
                                'signals_count': len(signals),
                                'execution_duration': execution_info['execution_time'],
                                'success': True,
                                'performance_metrics': self._calculate_performance_metrics(signals)
                            }
                            # 落库延后到auto_submit结果确定后,降级不留DB假success
                            execution_info['_pending_execution_data'] = execution_data
                        else:
                            execution_info.setdefault('persist_error', 'strategy_not_in_db')
                except Exception as e:
                    execution_info['persist_error'] = str(e)
                    self.logger.warning(f"保存执行结果到数据库失败: {e}")

            # 信号→订单转换 (P0-3修复)
            if signals and self._auto_submit_orders:
                try:
                    from core.trading.order_service import OrderService
                    from core.trading.signal_adapters import SignalToOrderConverter
                    from analysis.pattern_base import SignalType
                    _valid_trade_types = {SignalType.BUY, SignalType.SELL, SignalType.STRONG_BUY, SignalType.STRONG_SELL, SignalType.CLOSE_LONG, SignalType.CLOSE_SHORT}
                    order_service = None
                    try:
                        from core.containers.service_container import get_service_container
                        order_service = get_service_container().resolve(OrderService)
                    except Exception:
                        order_service = None
                    if order_service is None:
                        execution_info['order_submit_degraded'] = 'order_service_unavailable'
                        execution_info['success'] = False
                        self.logger.warning("OrderService 实例不可用，信号未下单")
                    else:
                        # P0: 只提交最新一根的信号。旧版把全部历史信号逐个下单,
                        # 一次执行可把数百个历史信号变成真实订单。
                        _latest_ts = data.index[-1] if len(data) else None
                        # 迭代101: 时间戳类型规范化比较。此前精确相等, 策略返
                        # datetime而索引是str/date时全部信号静默跳过且报success。
                        def _norm_ts(_v):
                            try:
                                import pandas as _pd
                                _t = _pd.Timestamp(_v)
                                return None if _t is _pd.NaT else _t
                            except Exception:
                                return None
                        _latest_norm = _norm_ts(_latest_ts)
                        # 新鲜度门:历史/断流旧bar与未来戳不得当实时信号下单
                        _max_age = self.__dict__.get('_auto_submit_max_age_seconds', 4 * 86400)
                        try:
                            if isinstance(_max_age, bool): raise ValueError('bool')
                            _max_age = float(_max_age)
                            import math as _mf
                            if not _mf.isfinite(_max_age) or not (0 < _max_age <= 30 * 86400):
                                _max_age = 4 * 86400  # inf不得绕过新鲜度门
                        except Exception:
                            _max_age = 4 * 86400
                        _stale = True
                        if _latest_norm is not None:
                            import pandas as _pd2
                            _now = _pd2.Timestamp.now(tz=_latest_norm.tz) if _latest_norm.tz else _pd2.Timestamp.now()
                            _age = (_now - _latest_norm).total_seconds()
                            _stale = _age > _max_age or _age < -300
                        if _stale:
                            execution_info['order_submit_degraded'] = 'stale_latest_bar'
                            execution_info['success'] = False
                            self.logger.warning(f"最新bar陈旧/未来({_latest_ts!r}),拒绝auto_submit")
                            raise RuntimeError('stale_latest_bar')
                        _matched_latest = 0
                        def _sig_ident(_s):
                            _m = getattr(_s, 'metadata', None) or {}
                            return (str(_m.get('stock_code') or _m.get('symbol') or ''),
                                    str(_m.get('account_id') or ''),
                                    str(_m.get('owner_id') or ''),
                                    str(_m.get('user_id') or getattr(_s,'user_id','') or ''),
                                    strategy_name)
                        _prev_type = {}
                        for _s in sorted(signals, key=lambda x: str(x.timestamp)):
                            if _norm_ts(_s.timestamp) != _latest_norm:
                                _prev_type[_sig_ident(_s)] = _s.signal_type
                        _latest_by_ident = {}
                        _conflict = False
                        for _s in signals:
                            if _norm_ts(_s.timestamp) == _latest_norm:
                                _k = _sig_ident(_s)
                                _old = _latest_by_ident.get(_k)
                                if _old is not None and (_old.signal_type != _s.signal_type
                                        or getattr(_old,'quantity',None) != getattr(_s,'quantity',None)
                                        or getattr(_old,'position_size',None) != getattr(_s,'position_size',None)
                                        or getattr(_old,'stop_loss',None) != getattr(_s,'stop_loss',None)
                                        or getattr(_old,'take_profit',None) != getattr(_s,'take_profit',None)
                                        or getattr(_old,'price',None) != getattr(_s,'price',None)):
                                    _conflict = True  # 同bar同标的冲突信号不静默丢弃报success
                                _latest_by_ident[_k] = _s
                        if _conflict:
                            execution_info['order_submit_degraded'] = 'conflicting_latest_signals'
                            execution_info['success'] = False
                            raise RuntimeError('conflicting_latest_signals')
                        for signal in _latest_by_ident.values():
                            if getattr(self, '_shutdown', False):
                                execution_info['order_submit_degraded'] = 'engine_shutdown_during_submit'
                                execution_info['success'] = False
                                break
                            _matched_latest += 1
                            if signal.signal_type == _prev_type.get(_sig_ident(signal)):
                                continue  # 同标的同账户与上一信号同向, 非状态跃迁
                            import math as _math
                            _price = float(signal.price or 0)
                            if not _math.isfinite(_price):
                                execution_info['order_submit_degraded'] = 'signal_price_not_finite'
                                execution_info['success'] = False
                                continue
                            # StrategySignal 无 symbol/account_id/quantity 字段:
                            # 真实标的/账户在 metadata, 数量在 position_size。
                            # 旧键恒空串致多标的同价信号被静默漏单。
                            _meta = getattr(signal, 'metadata', None) or {}
                            _key = (strategy_name, str(signal.timestamp),
                                    str(signal.signal_type), _price,
                                    str(_meta.get('stock_code') or _meta.get('symbol') or ''),
                                    str(_meta.get('account_id') or ''),
                                    str(getattr(signal, 'position_size', '') or ''),
                                    str(_meta.get('owner_id') or ''),
                                    str(_meta.get('user_id') or getattr(signal,'user_id','') or ''))
                            with self._submitted_keys_lock:
                                if _key in self._submitted_signal_keys:
                                    if self._submitted_signal_keys[_key] == 'unknown':
                                        execution_info['order_submit_degraded'] = 'create_unknown_pending_reconcile'
                                        execution_info['success'] = False
                                    continue  # 重复执行不重复下单;unknown不假报success
                                # 迭代101: 此前满10000全清, 在途预留一起丢
                                # 重执行旧信号重复下单。改LRU淘汰最旧。
                                while len(self._submitted_signal_keys) >= 10000:
                                    self._submitted_signal_keys.popitem(last=False)
                                self._submitted_signal_keys[_key] = True  # 先预留防并行双下单
                            def _release_key(_k=_key):
                                with self._submitted_keys_lock:
                                    self._submitted_signal_keys.pop(_k, None)
                            def _keep_key(_k=_key):
                                with self._submitted_keys_lock:
                                    self._submitted_signal_keys[_k] = True
                            if signal.signal_type not in _valid_trade_types:
                                _release_key()
                            if signal.signal_type in _valid_trade_types:
                                try:
                                    order_request = SignalToOrderConverter.convert(signal, strategy_name)
                                    _created = order_service.create_order(order_request) if order_request else None
                                except Exception as _ce:
                                    with self._submitted_keys_lock:
                                        self._submitted_signal_keys[_key] = 'unknown'
                                    execution_info['order_submit_degraded'] = f'create_unknown_pending_reconcile:{_ce}'
                                    execution_info['success'] = False
                                    continue
                                if order_request:
                                    if _created is None:
                                        _release_key()
                                        execution_info['order_submit_degraded'] = 'create_order_failed'
                                        execution_info['success'] = False
                                        self.logger.warning(f"策略 {strategy_name} 信号建单失败未登记: {order_request.stock_code}")
                                    else:
                                        # 已建单后 submit 异常/UNKNOWN/PENDING/TIMEOUT 均可能已派发:
                                        # 登记去重防重执行重复报单, 只有明确 failed/rejected 才可重试
                                        try:
                                            _sub = order_service.submit_order(_created.order_id)
                                        except Exception as _se:
                                            _keep_key()
                                            execution_info['order_submit_degraded'] = f'submit_exception_pending_reconcile:{_se}'
                                            execution_info['success'] = False
                                            continue
                                        _st = str(getattr(getattr(_sub, 'status', None), 'value', getattr(_sub, 'status', '')) or '').lower()
                                        if _st in ('success', 'simulated'):
                                            _keep_key()
                                            execution_info.setdefault('submitted_order_ids', []).append(_created.order_id)
                                        elif _st in ('failed', 'rejected', 'error'):
                                            _release_key()
                                            execution_info['order_submit_degraded'] = f'submit_failed:{_st}'
                                            execution_info['success'] = False
                                        else:
                                            _keep_key()
                                            execution_info.setdefault('pending_reconcile_order_ids', []).append(_created.order_id)
                                            execution_info['order_submit_degraded'] = f'submit_not_confirmed_pending_reconcile:{_st}'
                                            execution_info['success'] = False
                                else:
                                    _release_key()
                                    execution_info['order_submit_degraded'] = 'signal_convert_rejected'
                                    execution_info['success'] = False
                        # 迭代101: 有信号但零匹配最新bar不得报success
                        # (时间戳类型不一致静默漏单)
                        if signals and _matched_latest == 0:
                            execution_info['order_submit_degraded'] = 'no_signal_matched_latest_bar'
                            execution_info['success'] = False
                            self.logger.warning(
                                f"策略 {strategy_name} {len(signals)}个信号零匹配最新bar"
                                f" latest={_latest_ts!r}, 疑时间戳类型不一致/数据陈旧")
                except Exception as e:
                    if str(e) != 'stale_latest_bar':
                        execution_info['order_submit_degraded'] = f'convert_exception:{e}'
                    execution_info['success'] = False
                    self.logger.error(f"信号→订单转换失败: {e}", exc_info=True)

            _pend = execution_info.pop('_pending_execution_data', None)
            if _pend is not None:
                try:
                    _pend['success'] = __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(execution_info.get('success'))
                    if execution_info.get('order_submit_degraded'):
                        _pm = _pend.get('performance_metrics') or {}
                        if isinstance(_pm, dict):
                            _pm = dict(_pm); _pm['order_submit_degraded']=execution_info['order_submit_degraded']; _pend['performance_metrics']=_pm
                    _saved = self.database_service.save_execution_result(_pend)
                    execution_info['persisted'] = __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_saved)
                    if not execution_info['persisted']: execution_info['persist_error']='save_returned_false'
                except Exception as _pe:
                    execution_info['persisted']=False; execution_info['persist_error']=str(_pe)
            self._update_stats('success' if execution_info.get('success') else 'failure', execution_info['execution_time'])

            self.logger.info(
                f"策略执行成功: {strategy_name}, 信号数: {len(signals)}, 耗时: {execution_info['execution_time']:.3f}s")
            return signals, execution_info

        except Exception as e:
            execution_info['success'] = False
            execution_info['error_message'] = str(e)
            execution_info['execution_time'] = time.time() - start_time

            # 保存失败记录到数据库
            if save_to_db:
                try:
                    self._ensure_database_service()
                    if self.database_service:
                        # 获取策略ID
                        all_strategies = self.database_service.list_strategies() or []
                        strategy_id = None
                        for s in all_strategies:
                            if s['name'] == strategy_name:
                                strategy_id = s['id']
                                break

                        if strategy_id:
                            data_hash = self._generate_data_hash(data)
                            execution_data = {
                                'strategy_id': strategy_id,
                                'execution_time': datetime.now(),
                                'data_hash': data_hash,
                                'signals_count': 0,
                                'execution_duration': execution_info['execution_time'],
                                'success': False,
                                'error_message': str(e)
                            }
                            self.database_service.save_execution_result(execution_data)
                except Exception as db_e:
                    self.logger.warning(f"保存失败记录到数据库失败: {db_e}")

            # 更新统计
            self._update_stats('failure', execution_info['execution_time'])

            self.logger.error(f"策略执行失败: {strategy_name}, 错误: {e}")
            return [], execution_info


    def _run_batch_windowed(self, items, use_cache, save_to_db):
        """窗口提交防无界排队持data引用;shutdown逐项失败;整批超时标记未完成。"""
        from concurrent.futures import TimeoutError as _FTimeout
        results = {}
        _names = [n for n, _ in items]
        _keys = [n if _names.count(n) == 1 else f"{n}#{i}" for i, n in enumerate(_names)]
        # iter169: 编码须单射, 如 ["a#1","a","a"] 两 key 同为 a#1 静默丢结果
        _seen = {}
        for _i, _k in enumerate(_keys):
            if _k in _seen:
                _keys[_i] = f"{_k}#{_i}"
                while _keys[_i] in _seen:
                    _keys[_i] += f"#{_i}"
            _seen[_keys[_i]] = _i
        def _key(i, name):
            return _keys[i]
        if getattr(self, '_shutdown', False):
            for _i, (name, _d) in enumerate(items):
                results[_key(_i, name)] = ([], {'strategy_name': name, 'success': False,
                    'error_message': 'engine_shutdown', 'execution_time': 0.0})
            return results
        _window = max(1, self.max_workers * 4)
        _timeout = 3600
        try:
            import math as _m
            _raw_t = self.config.get('strategy_engine', {}).get('batch_timeout_seconds', 3600)
            if isinstance(_raw_t, bool) or not isinstance(_raw_t, (int, float)):
                raise ValueError('batch_timeout_seconds须为数值')
            _timeout = float(_raw_t)
            if not _m.isfinite(_timeout) or not (0 < _timeout <= 86400):
                _timeout = 3600
        except Exception:
            _timeout = 3600
        _deadline = time.time() + _timeout
        for _start in range(0, len(items), _window):
            _chunk = items[_start:_start + _window]
            futures = {}
            for _j, (name, data) in enumerate(_chunk):
                try:
                    _f = self.executor.submit(self.execute_strategy, name, data, use_cache, save_to_db)
                except RuntimeError as e:  # shutdown竞态逐项失败不整批崩
                    results[_key(_start + _j, name)] = ([], {'strategy_name': name, 'success': False,
                        'error_message': str(e), 'execution_time': 0.0})
                    continue
                futures[_f] = (_start + _j, name)
            try:
                for future in as_completed(futures, timeout=max(0.1, _deadline - time.time())):
                    _i, name = futures[future]
                    try:
                        results[_key(_i, name)] = future.result()
                    except Exception as e:
                        self.logger.error(f"批量执行策略失败 {name}: {e}")
                        results[_key(_i, name)] = ([], {'strategy_name': name, 'success': False,
                            'error_message': str(e), 'execution_time': 0.0})
            except _FTimeout:
                for _f, (_i, name) in futures.items():
                    if _key(_i, name) not in results:
                        _cancelled=_f.cancel()
                        results[_key(_i, name)] = ([], {'strategy_name': name, 'success': False,
                            'error_message': 'batch_timeout', 'execution_time': 0.0,
                            'pending_reconcile': not _cancelled,
                            'degraded': 'inflight_may_still_submit' if not _cancelled else None})
                # 超时后剩余窗口不再提交
                for _i in range(_start + _window, len(items)):
                    _n = items[_i][0]
                    results[_key(_i, _n)] = ([], {'strategy_name': _n, 'success': False,
                        'error_message': 'batch_timeout', 'execution_time': 0.0})
                break
        return results

    def execute_strategies_batch(self, strategy_names: List[str], data: pd.DataFrame,
                                 use_cache: bool = True, save_to_db: bool = True) -> Dict[str, Tuple[List[StrategySignal], Dict[str, Any]]]:
        """
        批量执行策略

        Args:
            strategy_names: 策略名称列表
            data: 市场数据
            use_cache: 是否使用缓存
            save_to_db: 是否保存到数据库

        Returns:
            策略名称到(信号列表, 执行信息)的映射
        """
        self.logger.info(f"开始批量执行策略: {len(strategy_names)}个策略")
        results = self._run_batch_windowed([(n, data) for n in strategy_names], use_cache, save_to_db)
        self.logger.info(f"批量执行策略完成: {len(results)}个结果")
        return results

    @measure_performance("StrategyEngine.execute_strategies_parallel")
    def execute_strategies_parallel(self, strategies_data: List[Tuple[str, pd.DataFrame]],
                                    use_cache: bool = True, save_to_db: bool = True) -> Dict[str, Tuple[List[StrategySignal], Dict[str, Any]]]:
        """
        并行执行不同数据的策略

        Args:
            strategies_data: (策略名称, 数据)元组列表
            use_cache: 是否使用缓存
            save_to_db: 是否保存到数据库

        Returns:
            策略名称到(信号列表, 执行信息)的映射
        """
        self.logger.info(f"开始并行执行策略: {len(strategies_data)}个任务")
        results = self._run_batch_windowed(list(strategies_data), use_cache, save_to_db)
        self.logger.info(f"并行执行策略完成: {len(results)}个结果")
        return results

    def get_execution_history(self, strategy_name: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        获取策略执行历史

        Args:
            strategy_name: 策略名称
            limit: 返回记录数限制

        Returns:
            执行历史列表
        """
        try:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
                self.last_history_error = 'invalid_limit'
                return None
            limit = min(limit, 5000)
            self._ensure_database_service()
            if not self.database_service:
                self.last_history_error = 'database_service_unavailable'
                return None

            # 按名精确查ID(全表扫描默认1000窗会漏查跌出窗口的策略)
            try:
                matched = self.database_service.list_strategies(name=strategy_name, limit=2)
            except TypeError:
                matched = [x for x in (self.database_service.list_strategies(limit=5000) or [])
                           if x.get('name') == strategy_name]
            if matched is None:
                self.last_history_error = getattr(
                    self.database_service, 'last_list_strategies_error', 'db_error')
                return None
            if not matched:
                self.logger.warning(f"未找到策略: {strategy_name}")
                self.last_history_error = 'strategy_not_found'
                return None
            if len(matched) > 1:
                self.last_history_error = 'strategy_name_ambiguous'
                return None
            strategy_id = matched[0]['id']
            # 服务按strategy_id查:传name恒空、数字名还会串到他策略记录
            result = self.database_service.get_execution_history(strategy_id, limit)
            self.last_history_error = getattr(
                self.database_service, 'last_execution_history_error', None)
            return result
        except Exception as e:
            self.logger.error(f"获取执行历史失败 {strategy_name}: {e}")
            self.last_history_error = str(e)
            return None

    def clear_cache(self, strategy_name: Optional[str] = None) -> bool:
        """
        清理缓存

        Args:
            strategy_name: 策略名称，None表示清理所有缓存

        Returns:
            bool: 是否按声明范围清理。单策略清理只走适配器的
            invalidate_by_strategy/clear_strategy(按策略分组失效);
            适配器不支持时拒绝并标 degraded,绝不全清命名空间
            却报只清该策略(iter209)。
        """
        if strategy_name is None:
            self.cache.clear()
            self.last_cache_clear_degraded = None
            self.logger.info("已清理所有策略缓存")
            return True
        if not isinstance(strategy_name, str) or not strategy_name.strip():
            self.last_cache_clear_degraded = \
                f'invalid_strategy_name:{strategy_name!r}'
            self.logger.warning(
                f"单策略缓存清理拒绝(策略名非法,不全清): {strategy_name!r}")
            return False
        _name = strategy_name.strip()
        for _method in ('invalidate_by_strategy', 'clear_strategy'):
            _fn = getattr(self.cache, _method, None)
            if callable(_fn):
                _n = _fn(_name)
                self.last_cache_clear_degraded = None
                self.logger.info(
                    f"已清理策略缓存: {_name} (via {_method}, 条目={_n})")
                return True
        self.last_cache_clear_degraded = \
            'cache_adapter_no_per_strategy_invalidate'
        self.logger.warning(
            f"单策略缓存清理未执行(degraded): 适配器不支持按策略失效,"
            f"拒绝全清命名空间冒充只清 {_name}")
        return False

    def get_engine_stats(self) -> Dict[str, Any]:
        """获取引擎统计信息"""
        with self._stats_lock:
            stats = self._execution_stats.copy()

        # 添加缓存统计
        stats['cache'] = self.cache.get_stats()

        # 计算平均执行时间
        if stats['total_executions'] > 0:
            stats['average_execution_time'] = stats['total_execution_time'] / \
                stats['total_executions']
        else:
            stats['average_execution_time'] = None

        # 计算成功率
        if stats['total_executions'] > 0:
            stats['success_rate'] = stats['successful_executions'] / \
                stats['total_executions']
        else:
            stats['success_rate'] = None

        # 添加线程池信息
        stats['thread_pool'] = {
            'max_workers': self.max_workers,
            'active_threads': self.executor._threads.__len__() if hasattr(self.executor, '_threads') else 0
        }

        return stats

    def get_available_strategies(self) -> List[Dict[str, Any]]:
        """获取可用策略列表（委托给StrategyFactory）

        Returns:
            List[Dict]: 策略列表，每个dict包含name和id
        """
        try:
            factory = self._factory()
            strategy_names = factory.get_available_strategies()

            # 转换为 {name, id} 格式
            result = []
            for name in strategy_names:
                metadata = factory.get_strategy_metadata(name)
                if metadata:
                    result.append({
                        'name': name,
                        'id': metadata.get('id', name),
                        'category': metadata.get('category', 'custom'),
                        'description': metadata.get('description', '')
                    })
                else:
                    result.append({'name': name, 'id': name})

            self.logger.debug(f"获取可用策略列表: {len(result)} 个")
            return result
        except Exception as e:
            self.logger.error(f"获取可用策略列表失败: {e}")
            self.last_available_error = str(e)
            return None

    def get_strategy_instance(self, strategy_name: str) -> Optional[BaseStrategy]:
        """获取策略实例（委托给StrategyFactory）

        Args:
            strategy_name: 策略名称

        Returns:
            BaseStrategy: 策略实例
        """
        try:
            factory = self._factory()
            strategy = factory.create_strategy(strategy_name, register=False)
            if strategy is None:
                self.logger.warning(f"策略不存在或创建失败: {strategy_name}")
            return strategy
        except Exception as e:
            self.logger.error(f"获取策略实例失败 {strategy_name}: {e}")
            return None

    def update_strategy_params(self, strategy_name: str, params: Dict[str, Any]) -> bool:
        """
        热更新策略参数（使用RLock保护并发安全）

        Args:
            strategy_name: 策略名称
            params: 参数字典

        Returns:
            bool: 更新是否成功
        """
        if getattr(self, '_shutdown', False):
            return False
        with self._strategy_update_lock:
            try:
                factory = self._factory()
                strategy = factory.create_strategy(strategy_name, register=False)
                if strategy is None:
                    self.logger.warning(f"策略不存在，无法热更新参数: {strategy_name}")
                    return False

                rejected = self._apply_params(strategy, params)
                if rejected:
                    self.logger.warning(f"热更新参数被拒绝 {strategy_name}: {rejected}")
                    return False
                # 持久化覆盖（下次 execute 新建实例时重放）+ 清该策略
                # 缓存，杜绝旧参数信号被继续命中
                import copy as _copy
                merged = _copy.deepcopy(self._strategy_params_override.get(strategy_name, {}))
                merged.update(_copy.deepcopy(params))
                if str(strategy_name) not in self._strategy_params_override and len(self._strategy_params_override) >= 512:
                    raise ValueError('策略参数覆盖登记超512上限拒绝')
                self._strategy_params_override[strategy_name] = merged
                if not self.clear_cache(strategy_name):
                    self.logger.warning(
                        f"热更新后单策略缓存未清理(degraded,旧信号可能命中): "
                        f"{strategy_name}")

                self.logger.info(f"策略参数热更新成功: {strategy_name}, params={params}")
                return True

            except Exception as e:
                self.logger.error(f"策略参数热更新失败 {strategy_name}: {e}")
                return False

    def shutdown(self, wait: bool = True):
        """
        关闭执行引擎

        Args:
            wait: 是否等待正在执行的任务完成
        """
        self.logger.info("正在关闭策略执行引擎...")
        self._shutdown = True  # 终态闸: shutdown 后 execute 不得复活
        self.executor.shutdown(wait=__import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(wait,default=True))

        # 统一缓存为共享服务,shutdown不清全表(连带清新引擎/其他使用者);
        # 本引擎信号缓存靠TTL/参数指纹失效
        self.logger.info("策略执行引擎已关闭")

    @staticmethod
    def _normalize_for_hash(value: Any) -> Any:
        """参数规范化：dict 键序无关、tuple/list 等价、Enum 取值、
        set 排序；类型仍可区分（1 / "1" / True 哈希不同）。"""
        if isinstance(value, Enum):
            return {'__enum__': f"{type(value).__module__}.{type(value).__qualname__}.{value.name}",
                    'value': StrategyEngine._normalize_for_hash(value.value)}
        if isinstance(value, dict):
            _items = [[StrategyEngine._normalize_for_hash(k),
                       StrategyEngine._normalize_for_hash(v)] for k, v in value.items()]
            _items.sort(key=lambda kv: json.dumps(kv[0], sort_keys=True, default=str))
            return {'__dict__': _items}
        if isinstance(value, (list, tuple)):
            return [StrategyEngine._normalize_for_hash(v) for v in value]
        if isinstance(value, (set, frozenset)):
            # 类型标记(iter190):set{1,2}与list[1,2]不得同哈希串号;
            # set/frozenset亦区分
            return {'__set__' if isinstance(value, set) else '__frozenset__':
                    sorted((StrategyEngine._normalize_for_hash(v) for v in value),
                           key=lambda v: json.dumps(v, sort_keys=True, default=str))}
        if isinstance(value, bool):
            return {'__bool__': value}
        if isinstance(value, float):
            if value != value:
                return '__nan__'
            if value in (float('inf'), float('-inf')):
                return {'__float__': str(value)}
            return {'__float__': value}
        if isinstance(value, int):
            return {'__int__': value}
        if isinstance(value, str):
            return {'__str__': value}
        if value is None:
            return None
        return {'__repr__': repr(value)}

    @classmethod
    def _params_fingerprint(cls, strategy_instance: Any,
                            overrides: Optional[Dict[str, Any]] = None) -> str:
        params: Dict[str, Any] = {}
        if hasattr(strategy_instance, 'get_parameters_dict'):
            try:
                params.update(__import__('copy').deepcopy(
                    strategy_instance.get_parameters_dict() or {}))
            except Exception:
                return f"uncacheable:{__import__('uuid').uuid4().hex}"
        if overrides:
            params.update(__import__('copy').deepcopy(overrides))
        normalized = cls._normalize_for_hash(params)
        return hashlib.sha256(
            json.dumps(normalized, sort_keys=True, default=str).encode()
        ).hexdigest()

    _CODE_FINGERPRINT_MAX_BYTES = 16 * 1024 * 1024

    def _code_fingerprint(self, strategy_instance: Any) -> str:
        """策略代码指纹：所在模块文件内容哈希（覆盖类外 helper）。

        流式分块哈希,单文件超上限返回 uncacheable(不截断哈希冒充全量);
        不再写只写不读的 (mtime,size) 备忘——内容哈希为准,同尺寸同
        mtime 改码不得陈旧命中。取不到文件时退到类源码。
        """
        cls = type(strategy_instance)

        def _hash_file(_h, _path):
            _total = 0
            with open(_path, 'rb') as _fh:
                while True:
                    _chunk = _fh.read(65536)
                    if not _chunk:
                        break
                    _total += len(_chunk)
                    if _total > self._CODE_FINGERPRINT_MAX_BYTES:
                        raise ValueError(
                            f'code file too large for fingerprint: {_path}')
                    _h.update(_chunk)
            return _total

        try:
            path = inspect.getfile(cls)
            _h = hashlib.sha256()
            _hash_file(_h, path)
            # 依赖一层:模块全局中函数/类所在文件变更也改指纹,防helper改动陈旧命中
            _mod = __import__('sys').modules.get(getattr(cls, '__module__', ''), None)
            _dep_paths = set()
            for _v in list(vars(_mod).values()) if _mod else []:
                try:
                    _f = inspect.getfile(_v)
                except Exception:
                    continue
                if _f and _f != path and _f.endswith('.py'):
                    _dep_paths.add(_f)
            for _f in sorted(_dep_paths)[:256]:
                try:
                    _h.update(_f.encode())
                    _hash_file(_h, _f)
                except ValueError:
                    raise
                except Exception:
                    _h.update(f"{_f}:missing".encode())
            return _h.hexdigest()
        except ValueError:
            # 超上限:必 miss,不退到 getsource 整读绕过上限
            return f"uncacheable:{__import__('uuid').uuid4().hex}"
        except Exception:
            pass
        try:
            return hashlib.sha256(inspect.getsource(cls).encode()).hexdigest()
        except Exception:
            # 源码不可得指纹与代码无关,改代码后陈旧命中(迭代102):必miss
            return f"uncacheable:{__import__('uuid').uuid4().hex}"

    def _registry_cache_identity(self) -> str:
        """registry/namespace 身份令牌:同一 registry 对象稳定不变,
        不同 registry(哪怕同名策略)互不串号。令牌挂在 registry 对象上,
        避免 id() 在对象回收后被复用撞键;挂不上时退回 id(对象存活期稳定)。"""
        registry = getattr(self, 'registry', None)
        if registry is None:
            return 'registry:none'
        token = getattr(registry, '_xiami_cache_identity', None)
        if isinstance(token, str) and token:
            return token
        token = __import__('uuid').uuid4().hex
        try:
            registry._xiami_cache_identity = token
        except Exception:
            return f'registry:id:{id(registry)}'
        # 回读确认真挂上(只读/代理对象可能静默吞写)
        if getattr(registry, '_xiami_cache_identity', None) != token:
            return f'registry:id:{id(registry)}'
        return token

    def _generate_cache_key(self, strategy_name: str, strategy_instance: Any,
                            data_hash: str,
                            overrides: Optional[Dict[str, Any]] = None) -> str:
        # 类身份必须进键:同名同模块不同类(同文件代码指纹相同、参数相同)
        # 跨 registry 时旧键完全相同,会把另一策略的信号当缓存命中串号。
        _cls = type(strategy_instance)
        _class_identity = f"{_cls.__module__}.{_cls.__qualname__}"
        return (f"{strategy_name}:"
                f"{_class_identity}:"
                f"{self._registry_cache_identity()}:"
                f"{self._params_fingerprint(strategy_instance, overrides)}:"
                f"{self._code_fingerprint(strategy_instance)}:"
                f"{data_hash}")

    @staticmethod
    def _apply_params(strategy: Any, params: Dict[str, Any]) -> List[str]:
        """把参数写进实例, 返回被拒绝的参数名列表。
        旧版未知参数/校验失败静默丢弃, 热更新仍报成功 (假成功)。"""
        from core.bool_parsing import receipt_ok as _receipt_ok
        rejected = []
        remaining = dict(params)
        if hasattr(strategy, 'set_parameter'):
            known = getattr(strategy, 'parameters', {}) or {}
            for key in list(remaining):
                if key in known:
                    try:
                        _r = strategy.set_parameter(key, remaining.pop(key))
                    except Exception:
                        rejected.append(key)
                    else:
                        # 'false'/error 回执不得因真值强转报成功
                        if not _receipt_ok(_r):
                            rejected.append(key)
        if remaining:
            if hasattr(strategy, 'update_params') or hasattr(strategy, 'set_params'):
                _fn = getattr(strategy, 'update_params', None) or getattr(strategy, 'set_params')
                try:
                    _r = _fn(remaining)
                except Exception:
                    rejected.extend(remaining)
                else:
                    if not _receipt_ok(_r, none_ok=True, payload_ok=True):
                        # 显式失败回执整批拒绝,不被回读巧合洗白
                        rejected.extend(remaining)
                    else:
                        # 回读核验:未知参数被静默忽略不得报成功
                        _known = getattr(strategy, 'parameters', {}) or {}
                        for _k, _v in remaining.items():
                            if isinstance(_known, dict) and _k in _known:
                                _cur = getattr(_known[_k], 'value', _known[_k])
                            elif hasattr(strategy, _k):
                                _cur = getattr(strategy, _k)
                            else:
                                rejected.append(_k)
                                continue
                            if _cur != _v:
                                rejected.append(_k)
            else:
                for key, value in remaining.items():
                    if (hasattr(strategy, key) and not key.startswith('_')
                            and key not in ('parameters', 'metadata', 'logger', 'name', 'strategy_name', 'status', 'created_at', 'updated_at', 'performance_metrics', 'database_id', 'strategy_id', 'id', 'is_active', 'enabled')
                            and not callable(getattr(strategy, key, None))):
                        setattr(strategy, key, value)
                    else:
                        rejected.append(key)
        return rejected

    def _generate_data_hash(self, data: pd.DataFrame) -> str:
        """全量数据哈希：hash_pandas_object 逐行哈希（含索引）+ 形状/
        列名/dtype。旧实现只看 head/tail，中间行变化不失效。"""
        row_hashes = pd.util.hash_pandas_object(data, index=True)
        h = hashlib.sha256()
        h.update(str(data.shape).encode())
        h.update(json.dumps([str(c) for c in data.columns]).encode())
        h.update(json.dumps([str(d) for d in data.dtypes]).encode())
        h.update(np.ascontiguousarray(row_hashes.to_numpy()).tobytes())
        # attrs 入哈希:同数据不同降级/来源披露不得共用缓存键
        try:
            h.update(json.dumps(getattr(data, 'attrs', {}) or {},
                                sort_keys=True, default=str).encode())
        except Exception:
            h.update(repr(getattr(data, 'attrs', None)).encode())
        return h.hexdigest()

    def _calculate_performance_metrics(self, signals: List[StrategySignal]) -> Dict[str, Any]:
        """计算性能指标，字段与PerformanceMetrics数据类对齐"""
        if not signals:
            return {
                'total_trades': 0, 'winning_trades': 0, 'losing_trades': 0,
                'total_return': None, 'annual_return': None,
                'sharpe_ratio': None, 'max_drawdown': None,
                'win_rate': None, 'profit_factor': None,
                'avg_win': None, 'avg_loss': None,
                'signal_count': 0, 'buy_signals': 0, 'sell_signals': 0,
                'assessed': False,
            }

        try:
            # SignalType枚举值小写(buy/sell),旧大写匹配恒空致绩效假空
            _sv = lambda s: str(getattr(s.signal_type, 'value', s.signal_type)).lower()
            buy_signals = [s for s in signals if _sv(s) in ('buy','strong_buy')]
            sell_signals = [s for s in signals if _sv(s) in ('sell','strong_sell')]
            hold_signals = [s for s in signals if _sv(s) not in ('buy','sell','strong_buy','strong_sell')]

            # 信号数单列,total_trades只计配对完成笔数(见paired_trades)
            import math as _mf
            _fin = lambda v: isinstance(v,(int,float)) and not isinstance(v,bool) and _mf.isfinite(v)
            buy_prices = [s.price for s in buy_signals if _fin(s.price) and s.price > 0]
            sell_prices = [s.price for s in sell_signals if _fin(s.price) and s.price > 0]
            buy_confidences = [s.confidence for s in buy_signals if _fin(s.confidence)]
            sell_confidences = [s.confidence for s in sell_signals if _fin(s.confidence)]

            avg_buy_price = np.mean(buy_prices) if buy_prices else None
            avg_sell_price = np.mean(sell_prices) if sell_prices else None
            avg_buy_confidence = np.mean(buy_confidences) if buy_confidences else None
            avg_sell_confidence = np.mean(sell_confidences) if sell_confidences else None

            sorted_signals = sorted(signals, key=lambda s: s.timestamp)
            # 按标的+账户FIFO配对,股数(position_size)参与货币盈亏;
            # 此前 returns 直接相加:仓位大小不影响总收益且回撤失真
            buy_queues = {}
            trades = []  # {return_pct, pnl_money, capital}
            _net_outflow = 0.0
            _peak_capital = 0.0
            _unmatched_sell_qty = 0.0
            def _qty_of(sig):
                _q = getattr(sig, 'position_size', None)
                if isinstance(_q, bool) or not isinstance(_q, (int, float)) \
                        or not _mf.isfinite(float(_q)) or float(_q) <= 0:
                    return None
                return float(_q)
            for s in sorted_signals:
                _md = getattr(s, 'metadata', None) or {}
                _key = (str(_md.get('symbol') or _md.get('stock_code') or ''),
                        str(_md.get('account_id') or ''))
                if _sv(s) in ('buy', 'strong_buy') and _fin(s.price) and s.price > 0:
                    _q = _qty_of(s)
                    buy_queues.setdefault(_key, []).append(
                        {'price': float(s.price), 'qty': _q,
                         'remaining': _q})
                    if _q is not None:
                        _net_outflow += float(s.price) * _q
                        _peak_capital = max(_peak_capital, _net_outflow)
                elif _sv(s) in ('sell', 'strong_sell') and _fin(s.price) and s.price > 0:
                    _sell_remaining = _qty_of(s)
                    _q_queue = buy_queues.get(_key) or []
                    while _q_queue and (_sell_remaining is None
                                        or _sell_remaining > 0):
                        _lot = _q_queue[0]
                        if _lot['remaining'] is None or _sell_remaining is None:
                            _matched = None
                            _q_queue.pop(0)
                            if _sell_remaining is not None:
                                _sell_remaining = 0.0
                        else:
                            _matched = min(_lot['remaining'], _sell_remaining)
                            _lot['remaining'] -= _matched
                            _sell_remaining -= _matched
                            if _lot['remaining'] <= 0:
                                _q_queue.pop(0)
                        _ret = (float(s.price) - _lot['price']) / _lot['price']
                        trades.append({
                            'return_pct': _ret,
                            'pnl_money': (_matched * (float(s.price) - _lot['price']))
                            if _matched is not None else None,
                            'capital': (_matched * _lot['price'])
                            if _matched is not None else None,
                        })
                        if _matched is not None:
                            _net_outflow -= float(s.price) * _matched
                    if _sell_remaining:
                        _unmatched_sell_qty += _sell_remaining
            returns = [_t['return_pct'] for _t in trades]
            paired_trades = len(trades)
            _open_lots = sum(len(_q) for _q in buy_queues.values())
            winning_trades = sum(1 for r in returns if r > 0)
            losing_trades = sum(1 for r in returns if r < 0)
            flat_trades = sum(1 for r in returns if r == 0)
            _money_basis = bool(trades) and all(
                _t['pnl_money'] is not None for _t in trades) \
                and _peak_capital > 0
            if _money_basis:
                # 权益=峰值占用资本+累计货币盈亏,总收益/回撤同口径
                _total_pnl = sum(_t['pnl_money'] for _t in trades)
                total_return = _total_pnl / _peak_capital
                _equity = _peak_capital
                _peak_equity = _peak_capital
                max_drawdown = 0.0
                for _t in trades:
                    _equity += _t['pnl_money']
                    _peak_equity = max(_peak_equity, _equity)
                    if _peak_equity > 0:
                        max_drawdown = max(
                            max_drawdown,
                            (_peak_equity - max(_equity, 0.0)) / _peak_equity)
                _return_basis = 'money_pnl_peak_capital'
                _assessed = True
                _degraded = bool(_open_lots or _unmatched_sell_qty)
                gross_profit = sum(_t['pnl_money'] for _t in trades
                                   if _t['pnl_money'] > 0)
                gross_loss = abs(sum(_t['pnl_money'] for _t in trades
                                     if _t['pnl_money'] < 0))
            elif trades:
                # 无仓位信息:等权逐笔复利(非相加),降级标注未评估
                _equity = 1.0
                _peak_equity = 1.0
                max_drawdown = 0.0
                for r in returns:
                    _equity *= (1.0 + r)
                    _peak_equity = max(_peak_equity, _equity)
                    if _peak_equity > 0:
                        max_drawdown = max(
                            max_drawdown,
                            (_peak_equity - max(_equity, 0.0)) / _peak_equity)
                total_return = _equity - 1.0
                _return_basis = 'equal_weight_compounded_no_position_size'
                _assessed = False
                _degraded = True
                gross_profit = sum(r for r in returns if r > 0)
                gross_loss = abs(sum(r for r in returns if r < 0))
            else:
                total_return = None
                max_drawdown = None
                _return_basis = 'no_paired_trades'
                _assessed = False
                _degraded = False
                gross_profit = gross_loss = 0.0
            avg_return = (sum(returns) / len(returns)) if returns else None
            avg_win = sum(r for r in returns if r > 0) / winning_trades if winning_trades > 0 else None
            avg_loss = sum(r for r in returns if r < 0) / losing_trades if losing_trades > 0 else None
            profit_factor = gross_profit / gross_loss if gross_loss > 0 else None
            _wl = winning_trades + losing_trades
            win_rate = winning_trades / _wl if _wl else None
            return_std = float(np.std(returns)) if len(returns) > 1 else 0.0
            sharpe_ratio = (avg_return / return_std) if (return_std > 0 and avg_return is not None) else None

            metrics = {
                'total_trades': paired_trades,
                'flat_trades': flat_trades,
                'assessed': _assessed,
                'degraded': _degraded,
                'return_basis': _return_basis,
                'open_lots': _open_lots,
                'unmatched_sell_qty': _unmatched_sell_qty,
                'winning_trades': winning_trades,
                'losing_trades': losing_trades,
                'total_return': round(total_return, 6) if total_return is not None else None,
                'annual_return': None,
                'sharpe_ratio': round(sharpe_ratio, 4) if sharpe_ratio is not None else None,
                'max_drawdown': round(max_drawdown, 6) if returns else None,
                'win_rate': round(win_rate, 4) if win_rate is not None else None,
                'profit_factor': round(profit_factor, 4) if profit_factor is not None else None,
                'avg_win': round(avg_win, 6) if avg_win is not None else None,
                'avg_loss': round(avg_loss, 6) if avg_loss is not None else None,
                'signal_count': len(signals),
                'buy_signals': len(buy_signals),
                'sell_signals': len(sell_signals),
                'hold_signals': len(hold_signals),
                'avg_buy_price': round(float(avg_buy_price), 4) if avg_buy_price is not None else None,
                'avg_sell_price': round(float(avg_sell_price), 4) if avg_sell_price is not None else None,
                'avg_buy_confidence': round(float(avg_buy_confidence), 4) if avg_buy_confidence is not None else None,
                'avg_sell_confidence': round(float(avg_sell_confidence), 4) if avg_sell_confidence is not None else None,
            }

            return metrics

        except Exception as e:
            self.logger.warning(f"计算性能指标失败: {e}")
            return {
                'total_trades': 0, 'winning_trades': 0, 'losing_trades': 0,
                'total_return': None, 'annual_return': None,
                'sharpe_ratio': None, 'max_drawdown': None,
                'win_rate': None, 'profit_factor': None,
                'avg_win': None, 'avg_loss': None,
                'signal_count': len(signals), 'assessed': False, 'error': str(e),
            }

    def _update_stats(self, result_type: str, execution_time: float = 0.0):
        """更新统计信息"""
        with self._stats_lock:
            self._execution_stats['total_executions'] += 1
            self._execution_stats['total_execution_time'] += execution_time

            if result_type == 'success':
                self._execution_stats['successful_executions'] += 1
            elif result_type == 'failure':
                self._execution_stats['failed_executions'] += 1
            elif result_type == 'cache_hit':
                self._execution_stats['cache_hits'] += 1
            elif result_type == 'cache_miss':
                self._execution_stats['cache_misses'] += 1

# 全局单例实例
_strategy_engine = None
_engine_lock = threading.Lock()

def get_strategy_engine() -> StrategyEngine:
    """获取策略执行引擎单例"""
    global _strategy_engine

    if _strategy_engine is None:
        with _engine_lock:
            if _strategy_engine is None:
                _strategy_engine = StrategyEngine()

    return _strategy_engine

def initialize_strategy_engine(max_workers: int = None, cache_size: int = 1000,
                               cache_ttl: int = 3600) -> StrategyEngine:
    """初始化策略执行引擎"""
    global _strategy_engine

    with _engine_lock:
        _old = _strategy_engine
        _new = StrategyEngine(max_workers=max_workers, cache_size=cache_size, cache_ttl=cache_ttl)
        if _old is not None:
            # 共享同一去重表+锁:旧引擎在途预留新引擎可见,防重执行重复报单
            _new._submitted_signal_keys = _old._submitted_signal_keys
            _new._submitted_keys_lock = _old._submitted_keys_lock
            import copy as _copy
            _new._strategy_params_override = _copy.deepcopy(
                getattr(_old, '_strategy_params_override', {}) or {})
            with _old._stats_lock:
                _new._execution_stats = dict(_old._execution_stats)
        _strategy_engine = _new
        if _old is not None and _old is not _new:
            try: _old.shutdown()
            except Exception: pass
    return _strategy_engine
