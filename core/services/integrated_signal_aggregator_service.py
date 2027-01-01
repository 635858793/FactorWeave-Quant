from loguru import logger
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
集成的智能信号聚合服务（TET模式）
使用TET统一数据框架获取多源数据，进行智能信号聚合分析
"""

import asyncio
from typing import Dict, List, Any, Optional
from datetime import datetime, timedelta
import pandas as pd

from core.services.base_service import CacheableService, ConfigurableService
from core.services.unified_data_manager import UnifiedDataManager, get_unified_data_manager
from core.services.asset_service import AssetService
from core.plugin_types import AssetType, DataType
from core.tet_data_pipeline import StandardQuery



class TETDataProvider:
    """基于TET框架的统一数据提供器"""

    def __init__(self, unified_data_manager: UnifiedDataManager, asset_service: AssetService):
        self.unified_data_manager = unified_data_manager
        self.asset_service = asset_service
        self.logger = logger.bind(module=self.__class__.__name__)
    @staticmethod
    def _source_problem(name, res, symbol):
        """每源核身份/新鲜/空:返回问题串或 None。

        身份:至少一列/键且每行非空,全部身份别名与请求 symbol 全互核;
        无身份记 identity_unverifiable(degraded),不判无问题。
        日期:全部日期别名逐一查未来/陈旧且别名间互核(相差>1天即冲突),
        只查首列会漏掉第二别名的陈旧/未来戳。
        """
        from core.symbol_identity import identity_conflict as _ic
        from datetime import date as _date
        _ID_COLS = ('symbol', 'code', 'stock_code', 'ts_code')
        _EMPTY = ('', 'nan', 'None', 'NaN', '<NA>', 'NaT')

        def _is_empty(v):
            if v is None or isinstance(v, bool):
                return True
            try:
                if pd.isna(v):
                    return True
            except (TypeError, ValueError):
                pass
            return str(v).strip() in _EMPTY

        def _parse_dates(vals):
            """一列日期值 -> list[date] 或 None(任一不可解析/空)。"""
            out = []
            for v in vals:
                if _is_empty(v) or isinstance(v, bool):
                    return None
                try:
                    if isinstance(v, (int, float)):
                        _f = float(v)
                        if _f != _f or abs(_f) == float('inf') or _f <= 0:
                            return None
                        _unit = 'ms' if abs(_f) >= 1e11 else 's'
                        _ts = pd.to_datetime(_f, unit=_unit)
                    else:
                        _ts = pd.to_datetime(v)
                except Exception:
                    return None
                if pd.isna(_ts):
                    return None
                out.append(_ts.date())
            return out or None

        def _dates_problem(alias_dates, max_days):
            """alias_dates: {别名: list[date]};全别名查未来/陈旧+互核。"""
            if not alias_dates:
                return 'stale_or_no_timestamp'
            _today = _date.today()
            _maxes = []
            for _dates in alias_dates.values():
                if any(d > _today for d in _dates):
                    return 'future_timestamp'
                _mx = max(_dates)
                if (_today - _mx).days > max_days:
                    return 'stale_or_no_timestamp'
                _maxes.append(_mx)
            if _maxes and (max(_maxes) - min(_maxes)).days > 1:
                return 'date_alias_mismatch'
            return None

        if name == 'kline_data':
            if res is None or not hasattr(res, 'empty') or res.empty:
                return 'empty'
            _id_cols = [c for c in _ID_COLS if c in res.columns]
            if not _id_cols:
                return 'identity_unverifiable'
            _id_vals = []
            for c in _id_cols:
                _col = list(res[c])
                if any(_is_empty(v) for v in _col):
                    return 'identity_unverifiable'
                _id_vals.extend(str(v) for v in _col)
            if _ic([str(symbol)] + _id_vals):
                return 'identity_mismatch'
            _alias_dates = {}
            for c in ('date', 'trade_date', 'datetime', 'timestamp'):
                if c in res.columns:
                    _parsed = _parse_dates(list(res[c]))
                    if _parsed is None:
                        return 'stale_or_no_timestamp'
                    _alias_dates[c] = _parsed
            if isinstance(res.index, pd.DatetimeIndex):
                _parsed = _parse_dates(list(res.index))
                if _parsed is None:
                    return 'stale_or_no_timestamp'
                _alias_dates['index'] = _parsed
            # 别名逐行互核:同行不同别名日期相差>1天即冲突
            _cols = list(_alias_dates.values())
            if len(_cols) > 1 and all(len(x) == len(res) for x in _cols):
                for _row in zip(*_cols):
                    if (max(_row) - min(_row)).days > 1:
                        return 'date_alias_mismatch'
            return _dates_problem(_alias_dates, 10)
        if not isinstance(res, dict) or not res:
            return 'empty'
        if res.get('_error'):
            return 'error'
        _id_keys = [c for c in _ID_COLS if c in res]
        if not _id_keys or any(_is_empty(res.get(c)) for c in _id_keys):
            return 'identity_unverifiable'
        if _ic([str(symbol)] + [str(res[c]) for c in _id_keys]):
            return 'identity_mismatch'
        # 技术指标由K线派生,自带 as_of/symbol(见 _get_technical_indicators)
        _max_days = 10 if name in ('fundamental_data', 'technical_indicators') else 5
        _alias_dates = {}
        for c in ('as_of', 'timestamp', 'date', 'trade_date', 'updated_at'):
            if c in res and not _is_empty(res.get(c)):
                _parsed = _parse_dates([res[c]])
                if _parsed is None:
                    return 'stale_or_no_timestamp'
                _alias_dates[c] = _parsed
        return _dates_problem(_alias_dates, _max_days)

    async def get_multi_source_data(self, symbol: str, asset_type: AssetType = AssetType.STOCK_A) -> Dict[str, Any]:
        """
        通过TET框架获取多源数据
        包括K线数据、技术指标、基本面数据等
        """
        try:
            self.logger.info(f" 通过TET框架获取多源数据: {symbol}")

            # 并行获取多种数据类型
            tasks = []

            # 1. 历史K线数据
            tasks.append(self._get_historical_kline(symbol, asset_type))

            # 2. 实时行情数据
            tasks.append(self._get_realtime_quote(symbol, asset_type))

            # 3. 基本面数据（如果支持）
            if asset_type == AssetType.STOCK_A:
                tasks.append(self._get_fundamental_data(symbol, asset_type))

            # 4. 技术指标数据（基于K线计算）
            tasks.append(self._get_technical_indicators(symbol, asset_type))

            # 等待所有任务完成
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # 整合结果(按任务名映射,非A股无基本面任务时索引不错位)
            _names = ['kline_data', 'realtime_data'] + \
                (['fundamental_data'] if asset_type == AssetType.STOCK_A else []) + \
                ['technical_indicators']
            multi_source_data = {'kline_data': pd.DataFrame(), 'realtime_data': {},
                                 'fundamental_data': {}, 'technical_indicators': {}}
            _degraded = []
            _problems = {}
            for _name, _res in zip(_names, results):
                if isinstance(_res, Exception):
                    _degraded.append(_name); _problems[_name] = 'exception'
                    if _name != 'kline_data':
                        multi_source_data[_name] = {'_error': str(_res)}
                else:
                    multi_source_data[_name] = _res
                    _prob = self._source_problem(_name, _res, symbol)
                    if _prob:
                        _degraded.append(_name); _problems[_name] = _prob
            multi_source_data['degraded_reasons'] = _problems
            multi_source_data['degraded_sources'] = sorted(set(_degraded))
            multi_source_data['degraded'] = bool(_degraded)

            self.logger.info(f" TET多源数据获取完成: {symbol}")
            return multi_source_data

        except Exception as e:
            self.logger.error(f" TET多源数据获取失败: {symbol} - {e}")
            return {
                'kline_data': pd.DataFrame(),
                'realtime_data': {'_error': str(e)},
                'fundamental_data': {'_error': str(e)},
                'technical_indicators': {'_error': str(e)},
                'degraded': True,
                'degraded_sources': ['all'],
                'error': str(e),
            }

    async def _get_historical_kline(self, symbol: str, asset_type: AssetType) -> pd.DataFrame:
        """获取历史K线数据"""
        try:
            loop = asyncio.get_event_loop()

            # 使用AssetService的TET模式API
            kdata = await loop.run_in_executor(
                None,
                self.asset_service.get_historical_data,
                symbol, asset_type, None, None, "D"
            )

            if kdata is not None and not kdata.empty:
                self.logger.info(f" TET K线数据获取成功: {symbol} | {len(kdata)} 条记录")
                return kdata
            else:
                self.logger.warning(f" TET K线数据为空: {symbol}")
                return pd.DataFrame()

        except Exception as e:
            self.logger.error(f" TET K线数据获取失败: {symbol} - {e}")
            return pd.DataFrame()

    async def _get_realtime_quote(self, symbol: str, asset_type: AssetType) -> Dict[str, Any]:
        """获取实时行情数据"""
        try:
            loop = asyncio.get_event_loop()

            # 通过UnifiedDataManager的TET管道获取实时数据
            realtime_data = await loop.run_in_executor(
                None,
                self.unified_data_manager.get_asset_data,
                symbol, asset_type, DataType.REAL_TIME_QUOTE
            )

            if realtime_data is not None and not realtime_data.empty:
                # 转换为字典格式
                latest_quote = realtime_data.iloc[-1].to_dict()
                self.logger.info(f" TET实时行情获取成功: {symbol}")
                return latest_quote
            else:
                self.logger.warning(f" TET实时行情为空: {symbol}")
                return {}

        except Exception as e:
            self.logger.warning(f" TET实时行情获取失败: {symbol} - {e}")
            return {'_error': str(e)}

    async def _get_fundamental_data(self, symbol: str, asset_type: AssetType) -> Dict[str, Any]:
        """获取基本面数据"""
        try:
            if asset_type != AssetType.STOCK_A:
                return {}

            loop = asyncio.get_event_loop()

            # 通过TET管道获取基本面数据
            fundamental_df = await loop.run_in_executor(
                None,
                self.unified_data_manager.get_asset_data,
                symbol, asset_type, DataType.FUNDAMENTAL
            )

            if fundamental_df is not None and not fundamental_df.empty:
                # 转换为字典格式
                fundamental_data = fundamental_df.iloc[-1].to_dict()
                self.logger.info(f" TET基本面数据获取成功: {symbol}")
                return fundamental_data
            else:
                self.logger.warning(f" TET基本面数据为空: {symbol}")
                return {}

        except Exception as e:
            self.logger.warning(f" TET基本面数据获取失败: {symbol} - {e}")
            return {'_error': str(e)}

    async def _get_technical_indicators(self, symbol: str, asset_type: AssetType) -> Dict[str, Any]:
        """基于K线数据计算技术指标"""
        try:
            # 先获取K线数据
            kdata = await self._get_historical_kline(symbol, asset_type)

            if kdata.empty:
                return {}

            # 计算常用技术指标
            indicators = {}

            # RSI
            if 'close' in kdata.columns and len(kdata) >= 14:
                indicators['rsi'] = self._calculate_rsi(kdata['close'])

            # MACD
            if 'close' in kdata.columns and len(kdata) >= 26:
                macd_data = self._calculate_macd(kdata['close'])
                indicators['macd'] = macd_data

            # 移动平均线
            if 'close' in kdata.columns:
                indicators['ma'] = {
                    'ma5': self._calculate_ma(kdata['close'], 5),
                    'ma10': self._calculate_ma(kdata['close'], 10),
                    'ma20': self._calculate_ma(kdata['close'], 20)
                }

            # KDJ
            if all(col in kdata.columns for col in ['high', 'low', 'close']) and len(kdata) >= 9:
                kdj_data = self._calculate_kdj(kdata)
                indicators['kdj'] = kdj_data

            indicators['symbol'] = symbol
            _kd = None
            for _c in ('date','trade_date','datetime','timestamp'):
                if _c in kdata.columns:
                    _kd = pd.to_datetime(kdata[_c], errors='coerce').max(); break
            if _kd is None and isinstance(kdata.index, pd.DatetimeIndex):
                _kd = kdata.index.max()
            indicators['as_of'] = str(_kd) if _kd is not None and not pd.isna(_kd) else None
            self.logger.info(f" 技术指标计算完成: {symbol} | {len(indicators)} 个指标")
            return indicators

        except Exception as e:
            self.logger.error(f" 技术指标计算失败: {symbol} - {e}")
            return {'_error': str(e)}

    def _calculate_rsi(self, prices: pd.Series, period: int = 14) -> float:
        """计算RSI"""
        try:
            from core.indicators.indicators_algorithm import calc_rsi
            rsi = calc_rsi(prices.astype('float64'), n=period)
            if rsi.empty or pd.isna(rsi.iloc[-1]):
                return None  # 无数据不编造中性RSI 50
            return float(rsi.iloc[-1])
        except Exception:
            return None

    def _calculate_macd(self, prices: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> Dict[str, float]:
        """计算MACD"""
        try:
            exp1 = prices.ewm(span=fast).mean()
            exp2 = prices.ewm(span=slow).mean()
            macd_line = exp1 - exp2
            signal_line = macd_line.ewm(span=signal).mean()
            histogram = macd_line - signal_line

            return {
                'dif': float(macd_line.iloc[-1]),
                'dea': float(signal_line.iloc[-1]),
                'histogram': float(histogram.iloc[-1])
            }
        except Exception:
            return {'dif': None, 'dea': None, 'histogram': None}  # 未知不补0

    def _calculate_ma(self, prices: pd.Series, period: int) -> float:
        """计算移动平均线"""
        try:
            ma = prices.rolling(window=period).mean()
            v = ma.iloc[-1] if not ma.empty else None
            return float(v) if v is not None and v == v else None
        except Exception:
            return None

    def _calculate_kdj(self, kdata: pd.DataFrame, period: int = 9) -> Dict[str, float]:
        """计算KDJ（委托给统一实现calc_kdj，仅返回最新值）"""
        from core.indicators.indicators_algorithm import calc_kdj
        try:
            k, d, j = calc_kdj(kdata['high'], kdata['low'], kdata['close'], n=period)
            def _last(s):
                v = s.iloc[-1] if not s.empty else None
                return float(v) if v is not None and v == v else None
            return {'k': _last(k), 'd': _last(d), 'j': _last(j)}
        except Exception:
            return {'k': None, 'd': None, 'j': None}  # 未知不补中性50


class IntegratedSignalAggregatorService(CacheableService, ConfigurableService):
    """
    集成的智能信号聚合服务（TET模式）

    信号聚合规则:
    - 优先级排序: 时间维度(最新信号) > 信号强度 > 信号源可信度
    - 去重策略: 同一资产+同一信号类型+5分钟内视为重复
    - 冲突处理: 看涨/看跌信号同时存在时，以信号强度较高者为准
    - 权重分配: 趋势类信号(0.35) > 反转类信号(0.25) > 成交量类(0.20) > 综合类(0.20)
    """

    def __init__(self):
        CacheableService.__init__(self, namespace='signal_aggregator')
        ConfigurableService.__init__(self)

        # TET框架组件
        self.unified_data_manager: Optional[UnifiedDataManager] = None
        self.asset_service: Optional[AssetService] = None

        # 数据提供器
        self.tet_data_provider: Optional[TETDataProvider] = None

        # 信号聚合器
        from gui.widgets.signal_aggregator import SignalAggregator
        from gui.widgets.signal_detectors.base_detector import SignalDetectorRegistry
        self.signal_aggregator = SignalAggregator()
        self.detector_registry = SignalDetectorRegistry()

        # 缓存
        self.cache_ttl = 300  # 5分钟缓存
        self._config_version = 0  # 权重/检测器变更递增,缓存键含版本失效

    async def initialize(self):
        """初始化服务"""
        try:
            logger.info("初始化智能信号聚合服务（TET模式）...")

            # 获取统一数据管理器
            self.unified_data_manager = get_unified_data_manager()
            if not self.unified_data_manager:
                raise RuntimeError("UnifiedDataManager未注册")

            # 验证TET模式是否启用
            if not self.unified_data_manager.tet_enabled:
                logger.warning("TET模式未启用，尝试初始化...")
                self.unified_data_manager._initialize_tet_pipeline()

            if not self.unified_data_manager.tet_enabled:
                raise RuntimeError("TET数据管道未启用")

            # 获取资产服务
            from core.containers import get_service_container
            container = get_service_container()
            if container:
                try:
                    self.asset_service = container.resolve(AssetService)
                    logger.info("AssetService注入成功")
                except Exception as e:
                    logger.warning(f" AssetService注入失败: {e}")
                    # 创建默认实例
                    self.asset_service = AssetService(self.unified_data_manager, getattr(self,'stock_service',None), container if 'container' in locals() else None)
            else:
                self.asset_service = AssetService(self.unified_data_manager, getattr(self,'stock_service',None), container if 'container' in locals() else None)

            # 初始化TET数据提供器
            self.tet_data_provider = TETDataProvider(
                self.unified_data_manager,
                self.asset_service
            )

            logger.info("智能信号聚合服务（TET模式）初始化完成")

        except Exception as e:
            logger.error(f" 服务初始化失败: {e}")
            raise

    def _signal_cache_key(self, symbol, asset_type) -> str:
        import hashlib as _h, json as _j
        _weights = getattr(getattr(self, 'signal_aggregator', None), 'signal_weights', {}) or {}
        try:
            _w = _j.dumps({str(k): repr(v) for k, v in sorted(_weights.items(), key=lambda x: str(x[0]))},
                          sort_keys=True)
        except Exception:
            _w = repr(_weights)
        _dets = getattr(getattr(self, 'detector_registry', None), 'detectors', {}) or {}
        _d = _j.dumps(sorted((str(k), id(v)) for k, v in _dets.items())) if isinstance(_dets, dict) else repr(_dets)
        _fp = _h.sha256((_w + '|' + _d).encode()).hexdigest()[:16]
        _av = getattr(asset_type, 'value', asset_type)
        _enc = _j.dumps([str(symbol), str(_av)], ensure_ascii=False, separators=(',', ':'))
        return f"tet_signals_v{getattr(self, '_config_version', 0)}_{_fp}_{_enc}"

    def _invalidate_signal_cache(self):
        self._config_version = getattr(self, '_config_version', 0) + 1
        try:
            self.clear_cache()
        except Exception:
            pass  # 键版本已保证旧缓存不命中

    async def analyze_stock_signals(self, symbol: str, asset_type: AssetType = AssetType.STOCK_A) -> List[Any]:
        """分析股票信号（TET模式）"""
        try:
            logger.info(f" 开始TET模式信号分析: {symbol}")

            # 检查缓存(键含配置版本+权重/检测器指纹,直改权重也失效)
            cache_key = self._signal_cache_key(symbol, asset_type)
            cached_result = self.get_from_cache(cache_key)
            if cached_result is not None:
                logger.info(f" 使用缓存的TET信号分析结果: {symbol}")
                return cached_result

            # 通过TET框架获取多源数据
            if not self.tet_data_provider:
                raise RuntimeError("TET数据提供器未初始化")

            multi_source_data = await self.tet_data_provider.get_multi_source_data(symbol, asset_type)

            # 提取各类数据
            kdata = multi_source_data.get('kline_data', pd.DataFrame())
            realtime_data = multi_source_data.get('realtime_data', {})
            fundamental_data = multi_source_data.get('fundamental_data', {})
            technical_indicators = multi_source_data.get('technical_indicators', {})

            # 构造情绪数据（从实时数据中提取或使用默认值）
            sentiment_data = self._extract_sentiment_data(realtime_data, fundamental_data)

            # 执行信号聚合
            alerts = self.signal_aggregator.process_data(
                kdata=kdata,
                technical_indicators=technical_indicators,
                sentiment_data=sentiment_data,
                fundamental_data=fundamental_data
            )

            # 缓存结果:子源降级/全空不缓存,防故障期真无信号毒化5分钟
            self.last_degraded_sources = multi_source_data.get('degraded_sources', [])
            if multi_source_data.get('degraded'):
                logger.warning(f"信号分析降级{self.last_degraded_sources},结果不缓存: {symbol}")
            else:
                self.put_to_cache(cache_key, alerts, ttl=self.cache_ttl)

            logger.info(f" TET模式信号分析完成: {symbol} | 生成 {len(alerts)} 个警报")
            return alerts

        except Exception as e:
            logger.error(f" TET模式信号分析失败: {symbol} - {e}")
            self.last_analysis_error = str(e)  # 失败与真无信号可区分
            return []

    def _extract_sentiment_data(self, realtime_data: Dict[str, Any], fundamental_data: Dict[str, Any]) -> Dict[str, Any]:
        """从实时和基本面数据中提取情绪指标"""
        sentiment_data = {}

        try:
            # 从实时数据计算简单情绪指标
            if 'change_percent' in realtime_data and isinstance(realtime_data['change_percent'],(int,float)) and not isinstance(realtime_data['change_percent'],bool) and __import__('math').isfinite(realtime_data['change_percent']):
                change_pct = float(realtime_data['change_percent'])
                # 将涨跌幅转换为恐贪指数（简化版）
                if change_pct > 5:
                    fear_greed = 80  # 贪婪
                elif change_pct > 2:
                    fear_greed = 65  # 乐观
                elif change_pct < -5:
                    fear_greed = 20  # 恐惧
                elif change_pct < -2:
                    fear_greed = 35  # 悲观
                else:
                    fear_greed = 50  # 中性

                sentiment_data['fear_greed_index'] = fear_greed

            # 从成交量数据估算资金流向
            if 'volume' in realtime_data and 'change_percent' in realtime_data and all(isinstance(realtime_data.get(k),(int,float)) and not isinstance(realtime_data.get(k),bool) and __import__('math').isfinite(realtime_data.get(k)) for k in ('volume','change_percent')):
                volume = float(realtime_data.get('volume', 0))
                change_pct = float(realtime_data.get('change_percent', 0))

                # 简化的资金流向计算
                if volume > 0 and change_pct > 0:
                    money_flow = min(0.8, volume / 10000000 * 0.1)  # 正向资金流
                elif volume > 0 and change_pct < 0:
                    money_flow = max(-0.8, -volume / 10000000 * 0.1)  # 负向资金流
                else:
                    money_flow = 0.0

                sentiment_data['money_flow'] = money_flow

            # 缺失不填中性默认值:无数据与真中性须可区分,下游按缺失降权
            sentiment_data.setdefault('money_flow', None)

        except Exception as e:
            logger.warning(f" 情绪数据提取失败: {e}")
            sentiment_data = {}  # 异常无数据,不编造中性情绪

        return sentiment_data

    def get_signal_statistics(self, symbol: str = None) -> Dict[str, Any]:
        """信号统计:单股请求只报单股真过滤结果;无历史可过滤时
        明示 scope=global,不把全局数标成单股。TET 可用性真探针
        (enabled strict 且 pipeline 非 None)。"""
        import copy as _copy
        from core.bool_parsing import strict_bool as _sb_stat
        try:
            _udm = getattr(self, 'unified_data_manager', None)
            _tet_enabled = _sb_stat(getattr(_udm, 'tet_enabled', False)) if _udm else False
            _tet_avail = bool(_tet_enabled and getattr(_udm, 'tet_pipeline', None) is not None)
            _det = {}
            try:
                _det = self.detector_registry.get_registry_info() or {}
            except Exception:
                _det = {}
            if symbol is not None and (not isinstance(symbol, str) or not symbol.strip()):
                return {'assessed': False, 'error': 'symbol_invalid',
                        'scope': 'none', 'tet_enabled': _tet_enabled,
                        'tet_pipeline_available': _tet_avail}
            if symbol:
                symbol = symbol.strip()
                _hist = getattr(self.signal_aggregator, 'signal_history', None)
                if isinstance(_hist, (list, tuple)):
                    from core.symbol_identity import canonical_key as _ck
                    _want = _ck(symbol)
                    _mine = [x for x in _hist
                             if _ck(getattr(x, 'symbol', None) or
                                    getattr(x, 'stock_code', None) or
                                    getattr(x, 'code', None)) == _want and _want]
                    _dirs = [str(getattr(x, 'direction', '')).lower() for x in _mine]
                    _scores = [float(x.score) for x in _mine
                               if isinstance(getattr(x, 'score', None), (int, float))
                               and not isinstance(x.score, bool)
                               and x.score == x.score and abs(x.score) != float('inf')]
                    return {'scope': 'symbol', 'symbol': symbol,
                            'symbol_matched': bool(_mine),
                            'total_signals': len(_mine),
                            'buy_signals': _dirs.count('buy'),
                            'sell_signals': _dirs.count('sell'),
                            'average_score': (sum(_scores) / len(_scores)) if _scores else None,
                            'data_source': 'TET Pipeline' if _tet_avail else 'signal_history',
                            'tet_enabled': _tet_enabled,
                            'tet_pipeline_available': _tet_avail,
                            'detector_info': _copy.deepcopy(_det)}
                # 无历史可真过滤:全局数明示 scope,不冒充单股
                stats = _copy.deepcopy(self.signal_aggregator.get_signal_statistics() or {})
                stats.update({'scope': 'global', 'symbol_requested': symbol,
                              'symbol_matched': False, 'assessed': False,
                              'error': 'symbol_filter_unavailable_global_stats_only',
                              'data_source': 'signal_aggregator_global',
                              'tet_enabled': _tet_enabled,
                              'tet_pipeline_available': _tet_avail,
                              'detector_info': _copy.deepcopy(_det)})
                stats.pop('symbol', None)
                return stats
            stats = _copy.deepcopy(self.signal_aggregator.get_signal_statistics() or {})
            stats.update({'scope': 'global',
                          'data_source': 'TET Pipeline' if _tet_avail else 'signal_aggregator_global',
                          'tet_enabled': _tet_enabled,
                          'tet_pipeline_available': _tet_avail,
                          'detector_info': _copy.deepcopy(_det)})
            for _k, _v in _det.items():  # 兼容旧键但不覆盖统计核心键
                stats.setdefault(_k, _copy.deepcopy(_v))
            return stats
        except Exception as e:
            logger.error(f" 获取信号统计失败: {e}")
            self.last_statistics_error = str(e)
            return {'assessed': False, 'error': str(e), 'scope': 'none'}

    def set_signal_weights(self, weights: Dict[str, float]) -> bool:
        """设置信号权重:未知键/全零结果整批拒绝不毒化;字符串键按
        枚举 value/name 归一到既有键(直加字符串键聚合器读不到)。"""
        try:
            import math as _math
            if not isinstance(weights, dict) or not weights:
                return False
            _cur = getattr(self.signal_aggregator, 'signal_weights', None)
            if not isinstance(_cur, dict) or not _cur:
                self.last_weights_error = 'signal_weights_unavailable'
                return False
            _keymap = {}
            for _k in _cur:
                _keymap[_k] = _k
                _keymap[str(getattr(_k, 'value', _k)).lower()] = _k
                _keymap[str(getattr(_k, 'name', _k)).lower()] = _k
            _pending = {}
            for _k, _v in weights.items():
                _real = _keymap.get(_k) or _keymap.get(str(_k).strip().lower())
                if _real is None:
                    logger.error(f" 信号权重未知键拒绝整批: {_k!r}")
                    self.last_weights_error = f'unknown_weight_key:{_k}'
                    return False
                if _real in _pending:
                    self.last_weights_error = f'duplicate_weight_key:{_k}'
                    return False
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not _math.isfinite(float(_v)) or float(_v) < 0:
                    logger.error(f" 信号权重非法拒绝整批: {_k}={_v!r}")
                    return False
                _pending[_real] = float(_v)
            _merged = dict(_cur); _merged.update(_pending)
            if sum(float(v) for v in _merged.values()
                   if isinstance(v, (int, float)) and not isinstance(v, bool)) <= 0:
                logger.error(" 信号权重全零拒绝(聚合将无权重)")
                self.last_weights_error = 'all_zero_weights'
                return False
            _snap = dict(_cur)
            _cur.update(_pending)
            if any(_cur.get(k) != v for k, v in _pending.items()):
                _cur.clear(); _cur.update(_snap)
                self.last_weights_error = 'weights_update_not_effective'
                return False
            self._invalidate_signal_cache()
            logger.info(f" 信号权重已更新: {weights}")
            return True
        except Exception as e:
            logger.error(f" 设置信号权重失败: {e}")
            self.last_weights_error = str(e)
            return False

    def add_custom_detector(self, name: str, detector) -> bool:
        """添加自定义信号检测器"""
        try:
            if not isinstance(name, str) or not name.strip() or detector is None:
                self.last_detector_error = 'detector name/detector invalid'
                return False
            self.detector_registry.register_detector(name, detector)
            _dets = getattr(self.detector_registry, 'detectors', {})
            if not isinstance(_dets, dict) or _dets.get(name) is not detector:
                self.last_detector_error = 'detector register not effective'
                return False
            self._invalidate_signal_cache()
            logger.info(f" 自定义检测器 {name} 已注册")
            return True
        except Exception as e:
            logger.error(f" 注册自定义检测器失败: {e}")
            self.last_detector_error = str(e)
            return False
