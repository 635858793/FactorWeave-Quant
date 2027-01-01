from loguru import logger
"""
统一资产服务
提供OpenBB风格的统一资产访问接口，支持多种资产类型
借鉴OpenBB的Provider模式，适配FactorWeave-Quant现有服务架构
"""

from typing import List, Dict, Any, Optional, Union
import pandas as pd

from ..plugin_types import AssetType, DataType
from .unified_data_manager import UnifiedDataManager
from .stock_service import StockService
from ..tet_data_pipeline import StandardQuery, StandardData
from core.bool_parsing import strict_bool, receipt_ok


class AssetService:
    """
    统一资产服务

    提供类似OpenBB的统一API接口：
    - asset_service.get_historical_data() ≈ obb.equity.price.historical()
    - asset_service.get_asset_list() ≈ obb.equity.search()
    - asset_service.get_real_time_data() ≈ obb.equity.price.quote()

    支持多种资产类型：股票、加密货币、期货、外汇等
    """

    def __init__(self,
                 unified_data_manager: UnifiedDataManager,
                 stock_service: StockService,
                 service_container):
        """
        初始化资产服务

        Args:
            unified_data_manager: 统一数据管理器
            stock_service: 股票服务
            service_container: 服务容器
        """
        self.unified_data_manager = unified_data_manager
        self.stock_service = stock_service
        self.service_container = service_container
        self.crypto_service = self.forex_service = self.fund_service = self.futures_service = None

        # 资产类型到服务的映射（用于优化特定资产类型的处理）
        self.asset_service_mapping = {
            AssetType.STOCK_A: self.stock_service,
            AssetType.INDEX: self.stock_service,  # 指数复用股票服务
            AssetType.FUND: self.stock_service,   # 基金复用股票服务
            # 其他资产类型通过UnifiedDataManager的TET管道处理
        }

        logger.info("AssetService初始化完成")

    def _tet_enabled(self) -> bool:
        """tet_enabled strict 解析:"false"字符串不得因真值冒充启用。"""
        return strict_bool(getattr(
            getattr(self, 'unified_data_manager', None), 'tet_enabled', False))

    def get_historical_data(self, symbol: str, asset_type: Union[AssetType, str],
                            start_date: str = None, end_date: str = None,
                            period: str = "D", provider: str = None, **kwargs) -> pd.DataFrame:
        """
        获取历史数据（OpenBB风格API）

        类似于：obb.equity.price.historical("AAPL", start_date="2024-01-01")

        Args:
            symbol: 交易代码
            asset_type: 资产类型（支持AssetType枚举或字符串）
            start_date: 开始日期
            end_date: 结束日期  
            period: 数据周期
            provider: 指定数据源
            **kwargs: 其他参数

        Returns:
            pd.DataFrame: 标准化的历史数据

        Examples:
            # 获取股票历史数据
            stock_data = asset_service.get_historical_data("000001", AssetType.STOCK_A)

            # 获取加密货币历史数据
            crypto_data = asset_service.get_historical_data("BTCUSDT", AssetType.CRYPTO)
        """
        try:
            # 确保asset_type是AssetType枚举
            if isinstance(asset_type, str):
                try:
                    asset_type = AssetType(asset_type)
                except ValueError:
                    raise ValueError(f"无效的资产类型: {asset_type!r},拒绝改道 STOCK_A")
            logger.info(f" AssetService获取历史数据: {symbol} ({asset_type.value})")

            # 优先使用TET管道
            if self._tet_enabled():
                logger.info(f" AssetService使用TET模式: {symbol}")
                result = self.unified_data_manager.get_asset_data(
                    symbol=symbol,
                    asset_type=asset_type,
                    data_type=DataType.HISTORICAL_KLINE,
                    period=period,
                    start_date=start_date,
                    end_date=end_date,
                    provider=provider,
                    **kwargs
                )
                if result is not None:
                    logger.info(f" AssetService TET模式成功: {symbol} | 记录数: {len(result)}")
                else:
                    logger.warning(f" AssetService TET模式返回空数据: {symbol}")
                return result
            else:
                logger.warning(f" TET模式未启用，降级到传统模式: {symbol}")

            if provider or kwargs.get('adjustment') not in (None, 'none'):
                # TET未启用时传统路径无法保证指定源/复权,拒绝静默换口径交付
                raise ValueError(f"指定数据源/复权需TET管道: provider={provider} adjustment={kwargs.get('adjustment')}")
            kwargs.pop('adjustment', None)
            # 降级到专用服务
            if asset_type in self.asset_service_mapping:
                service = self.asset_service_mapping[asset_type]
                if hasattr(service, 'get_stock_data'):
                    return service.get_stock_data(symbol, period, **kwargs)

            # 最后降级到UnifiedDataManager传统模式
            return self.unified_data_manager._legacy_get_stock_data(symbol, period, **kwargs)

        except Exception as e:
            logger.error(f"获取历史数据失败 {symbol}: {e}")
            self.last_query_error = str(e)
            _df = pd.DataFrame(); _df.attrs['error'] = str(e); return _df

    _MARKET_ALIASES = {'上海': 'SH', '上交所': 'SH', 'SH': 'SH', 'SSE': 'SH',
                       '深圳': 'SZ', '深交所': 'SZ', 'SZ': 'SZ', 'SZSE': 'SZ',
                       '北京': 'BJ', '北交所': 'BJ', 'BJ': 'BJ', 'BSE': 'BJ'}

    @classmethod
    def _norm_market(cls, value):
        if value is None:
            return None
        _v = str(value).strip()
        if _v in ('', 'all', '全部', 'ALL'):
            return None
        return cls._MARKET_ALIASES.get(_v, cls._MARKET_ALIASES.get(_v.upper(), _v.upper()))

    def get_asset_list(self, asset_type: Union[AssetType, str],
                       market: str = None, **filters) -> List[Dict[str, Any]]:
        """获取资产列表;未知filter报错,market/filters全路径统一过滤不静默忽略。"""
        _supported = {'status', 'name_contains', 'symbol', 'asset_type', 'market'}
        _unknown = set(filters) - _supported
        if _unknown:
            raise ValueError(f"get_asset_list未知filter拒绝静默忽略: {sorted(_unknown)}")
        if 'market' in filters:
            if market is not None and self._norm_market(filters['market']) != self._norm_market(market):
                raise ValueError("get_asset_list market参数与filter冲突")
            market = filters.pop('market')
        if isinstance(asset_type, str):
            try:
                asset_type = AssetType(asset_type)
            except ValueError:
                raise ValueError(f"无效的资产类型: {asset_type!r},拒绝改道 STOCK_A")
        if 'asset_type' in filters:
            _fat = filters.pop('asset_type')
            _fat = _fat.value if isinstance(_fat, AssetType) else str(_fat)
            if _fat != asset_type.value:
                raise ValueError("get_asset_list asset_type参数与filter冲突")
        try:
            logger.info(f"获取资产列表: {asset_type.value}")
            if self._tet_enabled():
                raw = self.unified_data_manager.get_asset_list(asset_type, market)
            elif asset_type in self.asset_service_mapping and hasattr(
                    self.asset_service_mapping[asset_type], 'get_stock_list'):
                raw = self.asset_service_mapping[asset_type].get_stock_list()
            else:
                raw = self.unified_data_manager._legacy_get_asset_list(asset_type, market)
            rows = self._standardize_asset_list(raw, asset_type)
            _want_market = self._norm_market(market)
            from core.symbol_identity import parse_symbol, symbols_match
            out = []
            for row in rows:
                if _want_market:
                    _row_market = self._norm_market(row.get('market'))
                    if not _row_market:
                        _row_market = parse_symbol(row.get('symbol'))[0]
                    if _row_market != _want_market:
                        continue
                if 'status' in filters and str(row.get('status')) != str(filters['status']):
                    continue
                if 'name_contains' in filters and str(filters['name_contains']) not in str(row.get('name') or ''):
                    continue
                if 'symbol' in filters and not symbols_match(row.get('symbol'), filters['symbol']):
                    continue
                out.append(row)
            return out
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"获取资产列表失败 {asset_type}: {e}")
            self.last_query_error = str(e)
            return []

    def get_real_time_data(self, symbols: List[str],
                           asset_type: AssetType) -> Dict[str, Any]:
        """实时行情:逐行身份互核+时间戳新鲜度;错symbol/陈旧/degraded行拒绝挂请求symbol。"""
        result = {}
        _status = {}
        try:
            logger.info(f"获取实时数据: {symbols} ({asset_type.value})")
            for symbol in symbols:
                try:
                    if not self._tet_enabled():
                        result[symbol] = None; _status[symbol] = 'unavailable_tet_disabled'
                        continue
                    data = self.unified_data_manager.get_asset_data(
                        symbol=symbol, asset_type=asset_type,
                        data_type=DataType.REAL_TIME_QUOTE)
                    row, status = self._validate_quote(symbol, data)
                    result[symbol] = row; _status[symbol] = status
                except Exception as e:
                    logger.warning(f"获取 {symbol} 实时数据失败: {e}")
                    result[symbol] = None; _status[symbol] = f'error:{e}'
            self.last_quote_status = _status
            return result
        except Exception as e:
            logger.error(f"获取实时数据失败: {e}")
            self.last_query_error = str(e)
            self.last_quote_status = {s: f'error:{e}' for s in symbols}
            return {s: None for s in symbols}

    @staticmethod
    def _validate_quote(symbol, data):
        """返回(row|None,status)。身份/新鲜度/degraded任一不过即拒绝。"""
        from core.bool_parsing import strict_bool
        from core.symbol_identity import symbols_match
        if data is None:
            return None, 'empty'
        _attrs = getattr(data, 'attrs', {}) or {}
        for _k in ('error',):
            if _attrs.get(_k):
                return None, f'error:{_attrs[_k]}'
        for _k in ('degraded', 'partial', 'stale'):
            if strict_bool(_attrs.get(_k)):
                return None, _k
        if str(_attrs.get('status') or '').strip().lower() in ('degraded', 'partial', 'stale', 'error', 'failed'):
            return None, str(_attrs['status']).lower()
        if isinstance(data, dict):
            rows = [data]
        elif isinstance(data, (list, tuple)):
            rows = [r for r in data if isinstance(r, dict)]
            if len(rows) != len(data):
                return None, 'invalid_rows'
        elif hasattr(data, 'to_dict'):
            if getattr(data, 'empty', True):
                return None, 'empty'
            rows = data.to_dict('records')
        else:
            return None, 'invalid_type'
        if not rows:
            return None, 'empty'
        # 身份全列逐行互核;无身份列=未知标的拒绝
        _id_cols = [c for c in ('symbol', 'code', 'stock_code', 'ts_code', 'ticker')
                    if any(c in r for r in rows)]
        if not _id_cols:
            return None, 'identity_unknown'
        for r in rows:
            for c in _id_cols:
                if c not in r or not symbols_match(r[c], symbol):
                    return None, 'identity_mismatch'
            for _k in ('degraded', 'partial', 'stale'):
                if strict_bool(r.get(_k)):
                    return None, _k
            if str(r.get('status') or '').strip().lower() in ('degraded', 'partial', 'stale'):
                return None, str(r['status']).lower()
        # 时间戳:须可解析,取最新行(不盲取末行);重复最新时刻冲突拒绝;未来/陈旧拒绝
        _ts_col = next((c for c in ('timestamp', 'datetime', 'time', 'date', 'trade_date')
                        if any(c in r for r in rows)), None)
        if _ts_col is None:
            return None, 'timestamp_unknown'
        import pandas as _pd
        _parsed = []
        for r in rows:
            try:
                _t = _pd.to_datetime(r.get(_ts_col), errors='raise')
            except Exception:
                return None, 'timestamp_invalid'
            if _t is None or _pd.isna(_t):
                return None, 'timestamp_invalid'
            _parsed.append(_pd.Timestamp(_t))
        _latest = max(_parsed)
        _winners = [r for r, t in zip(rows, _parsed) if t == _latest]
        if len(_winners) > 1 and any(w != _winners[0] for w in _winners[1:]):
            return None, 'duplicate_timestamp_conflict'
        _now = _pd.Timestamp.now(tz=_latest.tz) if _latest.tz is not None else _pd.Timestamp.now()
        _age = (_now - _latest).total_seconds()
        if _age < -300:
            return None, 'future_quote'
        if _age > 15 * 60:
            return None, 'stale'
        row = dict(_winners[0])
        row['_quote_status'] = 'fresh'
        row['_quote_age_seconds'] = _age
        return row, 'fresh'

    def get_market_list(self, asset_type: AssetType = None) -> List[Dict[str, Any]]:
        """
        获取市场列表

        Args:
            asset_type: 资产类型过滤

        Returns:
            List[Dict]: 市场信息列表
        """
        try:
            if self._tet_enabled() and self.unified_data_manager.tet_pipeline:
                # 通过TET管道获取市场列表
                markets = []

                # 获取所有支持的资产类型的市场
                asset_types = [asset_type] if asset_type else [
                    AssetType.STOCK_A, AssetType.CRYPTO, AssetType.FUTURES, AssetType.FOREX
                ]

                for at in asset_types:
                    try:
                        # 通过数据源路由器获取支持该资产类型的市场
                        router = self.unified_data_manager.tet_pipeline.router
                        available_sources = router._get_available_sources(at)

                        for source_id in available_sources:
                            source = router.get_data_source(source_id)
                            if source and hasattr(source.plugin, 'get_market_list'):
                                source_markets = source.plugin.get_market_list()
                                markets.extend(source_markets)

                    except Exception as e:
                        logger.debug(f"获取 {at.value} 市场列表失败: {e}")

                return markets

            # 降级到默认市场列表
            return self._get_default_markets(asset_type)

        except Exception as e:
            logger.error(f"获取市场列表失败: {e}")
            return self._get_default_markets(asset_type)

    def _standardize_asset_list(self, raw_data: Any, asset_type: AssetType) -> List[Dict[str, Any]]:
        """
        标准化资产列表格式

        Args:
            raw_data: 原始资产数据
            asset_type: 资产类型

        Returns:
            List[Dict]: 标准化资产列表
        """
        if not raw_data:
            return []

        standardized = []

        try:
            # 处理不同格式的原始数据
            if isinstance(raw_data, pd.DataFrame):
                for row_dict in raw_data.to_dict('records'):
                    _ids = [row_dict[c] for c in ('symbol','code','stock_code','ts_code','ticker') if row_dict.get(c) not in (None,'')]
                    from core.symbol_identity import identity_conflict as _ic
                    if _ids and _ic(_ids):
                        continue  # 身份别名冲突行丢弃不串号
                    standardized.append({
                        'symbol': _ids[0] if _ids else '',
                        'name': row_dict.get('name', row_dict.get('名称', '')),
                        'asset_type': asset_type.value,
                        'market': row_dict.get('market', row_dict.get('市场', '')),
                        'status': str(row_dict.get('status', row_dict.get('状态', 'unknown')) or 'unknown')
                    })
            elif isinstance(raw_data, list):
                for item in raw_data:
                    if isinstance(item, dict):
                        _ids = [item[c] for c in ('symbol','code','stock_code','ts_code','ticker') if item.get(c) not in (None,'')]
                        from core.symbol_identity import identity_conflict as _ic
                        if _ids and _ic(_ids):
                            continue
                        standardized.append({
                            'symbol': _ids[0] if _ids else '',
                            'name': item.get('name', item.get('名称', '')),
                            'asset_type': asset_type.value,
                            'market': item.get('market', item.get('市场', '')),
                            'status': str(item.get('status', item.get('状态', 'unknown')) or 'unknown')
                        })

        except Exception as e:
            logger.error(f"标准化资产列表失败: {e}")

        return standardized

    def _get_default_markets(self, asset_type: AssetType = None) -> List[Dict[str, Any]]:
        """
        获取默认市场列表

        Args:
            asset_type: 资产类型过滤

        Returns:
            List[Dict]: 默认市场列表
        """
        default_markets = {
            AssetType.STOCK_A: [
                {'id': 'sh', 'name': '上海证券交易所', 'asset_type': 'STOCK'},
                {'id': 'sz', 'name': '深圳证券交易所', 'asset_type': 'STOCK'},
                {'id': 'bj', 'name': '北京证券交易所', 'asset_type': 'STOCK'}
            ],
            AssetType.CRYPTO: [
                {'id': 'binance', 'name': 'Binance', 'asset_type': 'CRYPTO'},
                {'id': 'coinbase', 'name': 'Coinbase', 'asset_type': 'CRYPTO'},
                {'id': 'okx', 'name': 'OKX', 'asset_type': 'CRYPTO'}
            ],
            AssetType.FUTURES: [
                {'id': 'shfe', 'name': '上海期货交易所', 'asset_type': 'FUTURES'},
                {'id': 'dce', 'name': '大连商品交易所', 'asset_type': 'FUTURES'},
                {'id': 'czce', 'name': '郑州商品交易所', 'asset_type': 'FUTURES'},
                {'id': 'cffex', 'name': '中国金融期货交易所', 'asset_type': 'FUTURES'}
            ],
            AssetType.FOREX: [
                {'id': 'forex_major', 'name': '主要货币对', 'asset_type': 'FOREX'},
                {'id': 'forex_minor', 'name': '次要货币对', 'asset_type': 'FOREX'},
                {'id': 'forex_exotic', 'name': '奇异货币对', 'asset_type': 'FOREX'}
            ]
        }

        if asset_type:
            return default_markets.get(asset_type, [])

        # 返回所有市场
        all_markets = []
        for markets in default_markets.values():
            all_markets.extend(markets)

        return all_markets

    def get_supported_asset_types(self) -> List[AssetType]:
        """
        获取支持的资产类型列表

        Returns:
            List[AssetType]: 支持的资产类型
        """
        try:
            if self._tet_enabled() and self.unified_data_manager.tet_pipeline:
                # 通过TET管道查询所有支持的资产类型
                router = self.unified_data_manager.tet_pipeline.router
                supported_types = set()

                for source_id in router.data_sources:
                    source = router.get_data_source(source_id)
                    if source and hasattr(source.plugin, 'get_supported_asset_types'):
                        try:
                            types = source.plugin.get_supported_asset_types()
                            supported_types.update(types)
                        except Exception as e:
                            logger.debug(f"获取 {source_id} 支持的资产类型失败: {e}")

                return list(supported_types)

            # 降级到默认支持的类型
            return [AssetType.STOCK_A, AssetType.INDEX, AssetType.FUND]

        except Exception as e:
            logger.error(f"获取支持的资产类型失败: {e}")
            return [AssetType.STOCK_A]

    def get_provider_info(self, asset_type: AssetType = None) -> List[Dict[str, Any]]:
        """
        获取数据源提供商信息

        Args:
            asset_type: 资产类型过滤

        Returns:
            List[Dict]: 提供商信息列表
        """
        try:
            providers = []

            if self._tet_enabled() and self.unified_data_manager.tet_pipeline:
                router = self.unified_data_manager.tet_pipeline.router

                for source_id in router.data_sources:
                    source = router.get_data_source(source_id)
                    if source:
                        try:
                            # 检查是否支持指定的资产类型
                            if asset_type:
                                supported_types = source.plugin.get_supported_asset_types()
                                if asset_type not in supported_types:
                                    continue

                            provider_info = {
                                'id': source_id,
                                'name': getattr(source.plugin, 'name', source_id),
                                'description': getattr(source.plugin, 'description', ''),
                                'supported_asset_types': [t.value for t in source.plugin.get_supported_asset_types()],
                                'supported_data_types': [t.value for t in source.plugin.get_supported_data_types()],
                                'status': 'active' if strict_bool(source.is_connected()) else 'inactive'
                            }

                            providers.append(provider_info)

                        except Exception as e:
                            logger.debug(f"获取 {source_id} 提供商信息失败: {e}")

            return providers

        except Exception as e:
            logger.error(f"获取提供商信息失败: {e}")
            return []

    def health_check(self) -> Dict[str, Any]:
        """
        检查资产服务健康状态

        Returns:
            Dict[str, Any]: 健康状态信息
        """
        try:
            logger.info(f"健康检查: {self.__class__.__name__}")
            
            status = {
                'service_name': 'AssetService',
                'status': 'healthy',
                'tet_enabled': self._tet_enabled(),
                'supported_asset_types': [t.value for t in self.get_supported_asset_types()],
                'provider_count': 0,
                'issues': []
            }

            try:
                # 检查TET管道状态
                if not self._tet_enabled():
                    status['issues'].append('TET数据管道未启用')
                    status['status'] = 'degraded'

                # 检查提供商状态
                providers = self.get_provider_info()
                status['provider_count'] = len(providers)

                active_providers = [p for p in providers if p['status'] == 'active']
                if len(active_providers) == 0:
                    status['issues'].append('没有活跃的数据提供商')
                    status['status'] = 'degraded'

                # 检查核心服务
                if not self.stock_service:
                    status['issues'].append('股票服务不可用')
                    status['status'] = 'error'

                if not self.unified_data_manager:
                    status['issues'].append('统一数据管理器不可用')
                    status['status'] = 'error'

                # 检查各个子服务状态(单个子服务抛错只降级该项,不吞全表)
                def _health_of(_svc, _missing):
                    if not _svc:
                        return _missing
                    try:
                        return _svc.health_check()
                    except Exception as _e:
                        return {'status': 'error', 'error': str(_e)}
                service_states = {
                    'unified_data_manager': _health_of(self.unified_data_manager, {'status': 'not_configured'}),
                    'stock_service': _health_of(self.stock_service, False),
                    'crypto_service': _health_of(getattr(self, 'crypto_service', None), {'status': 'not_configured'}),
                    'forex_service': _health_of(getattr(self, 'forex_service', None), {'status': 'not_configured'}),
                    'fund_service': _health_of(getattr(self, 'fund_service', None), {'status': 'not_configured'}),
                    'futures_service': _health_of(getattr(self, 'futures_service', None), {'status': 'not_configured'})
                }

                # 子服务状态全量披露进返回体:not_configured 不得藏在 healthy 后面
                status['service_states'] = service_states
                status['not_configured'] = [
                    _n for _n, _s in service_states.items()
                    if isinstance(_s, dict) and _s.get('status') == 'not_configured']
                if status['not_configured']:
                    status['issues'].append(
                        f"子服务未配置: {', '.join(status['not_configured'])}")
                    if status.get('status') == 'healthy':
                        status['status'] = 'degraded'
                def _state_ok(_state):
                    """子服务健康回执标记互核:status healthy/ok 也须
                    degraded/partial/error/errors/success/ok/issues 全部
                    一致无异常,任一降级/失败标记一律不健康。"""
                    if isinstance(_state, dict):
                        _st = str(_state.get('status') or '').strip().lower()
                        if _st not in ('healthy', 'ok', 'not_configured'):
                            return False
                        if _state.get('issues'):
                            return False
                        _probe = dict(_state)
                        _probe['status'] = 'healthy'  # not_configured已单独披露降级
                        return receipt_ok(_probe)
                    return strict_bool(_state)

                all_healthy = True
                for service_name, state in service_states.items():
                    if not _state_ok(state):
                        logger.warning(f"服务 {service_name} 状态异常: {state}")
                        all_healthy = False
                        if isinstance(state, dict):
                            _detail = (f"status={state.get('status')!r} "
                                       f"degraded={state.get('degraded')!r} "
                                       f"error={state.get('error')!r} "
                                       f"success={state.get('success')!r}")
                        else:
                            _detail = repr(state)
                        status['issues'].append(f'{service_name}状态异常: {_detail}')

                if all_healthy and status.get('status') == 'healthy':
                    logger.info("所有资产服务健康状态正常")
                else:
                    logger.warning("部分资产服务状态异常")
                    if status.get('status') != 'error':
                        status['status'] = 'degraded'

            except Exception as e:
                status['status'] = 'error'
                status['issues'].append(f'健康检查异常: {str(e)}')
                logger.error(f"健康检查失败: {e}")

            return status

        except Exception as e:
            logger.error(f"健康检查失败: {e}")
            return {
                'service_name': 'AssetService',
                'status': 'error',
                'error': str(e)
            }

# 便捷函数


def create_asset_service(unified_data_manager: UnifiedDataManager,
                         stock_service: StockService,
                         service_container) -> AssetService:
    """
    创建资产服务实例

    Args:
        unified_data_manager: 统一数据管理器
        stock_service: 股票服务
        service_container: 服务容器

    Returns:
        AssetService: 资产服务实例
    """
    return AssetService(unified_data_manager, stock_service, service_container)
