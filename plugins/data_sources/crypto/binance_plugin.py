"""
币安加密货币数据源插件（生产级）

提供币安交易所数字货币数据获取功能，支持：
- 主流数字货币实时价格
- 历史K线数据（多周期）
- 市场深度数据
- 交易对信息
- 24小时统计数据
- WebSocket实时推送

技术特性：
- 异步初始化（快速启动）
- HTTP连接池（高并发）
- WebSocket连接池（实时推送）
- 智能限流（1200次/分钟）
- 自动重试（指数退避）
- LRU缓存（提升性能）
- 健康检查（自动熔断）

作者: FactorWeave-Quant 开发团队
版本: 2.0.0 (生产级)
日期: 2025-10-17
"""

import time
import json
from typing import Dict, List, Optional, Any
from datetime import datetime, timedelta
import pandas as pd
import numpy as np
from loguru import logger

# 导入模板基类
import sys
from pathlib import Path

# 使用相对导入templates（避免sys.path操作）
from plugins.data_sources.templates.http_api_plugin_template import HTTPAPIPluginTemplate
from plugins.data_sources.templates.websocket_plugin_template import WebSocketPluginTemplate
from core.plugin_types import PluginType, AssetType, DataType

logger = logger.bind(module=__name__)



def _valid_limit(limit) -> bool:
    return isinstance(limit, int) and not isinstance(limit, bool) and limit > 0


def _empty_error_df(obj=None, msg=None):
    """空表带错误标记:故障/无数据不冒充正常空结果。"""
    df = pd.DataFrame()
    _e = msg or getattr(obj, 'last_error', None) or 'empty_or_unavailable'
    df.attrs.update({'error': str(_e), 'degraded': True, 'stale': True})
    return df


class BinancePlugin(HTTPAPIPluginTemplate):
    """
    币安加密货币数据源插件（生产级）

    继承自HTTPAPIPluginTemplate，获得：
    - 异步初始化
    - 连接池管理
    - 智能重试
    - 限流控制
    - 缓存优化
    - 健康检查
    """

    def __init__(self):
        """初始化币安插件"""
        # 插件基本信息（在super().__init__()之前定义，因为父类会调用_get_default_config）
        self.plugin_id = "data_sources.crypto.binance_plugin"
        self.name = "Binance加密货币数据源"
        self.version = "2.0.0"
        self.description = "提供币安交易所数字货币实时和历史数据，生产级实现"
        self.author = "FactorWeave-Quant 开发团队"

        # 插件类型标识
        self.plugin_type = PluginType.DATA_SOURCE_CRYPTO

        # 币安特定配置（在super().__init__()之前定义）
        self.BINANCE_CONFIG = {
            # API端点
            'base_url': 'https://api.binance.com',
            'ws_url': 'wss://stream.binance.com:9443/ws',

            # API路径
            'api_endpoints': {
                'ping': '/api/v3/ping',
                'time': '/api/v3/time',
                'exchange_info': '/api/v3/exchangeInfo',
                'klines': '/api/v3/klines',
                'ticker_24hr': '/api/v3/ticker/24hr',
                'ticker_price': '/api/v3/ticker/price',
                'depth': '/api/v3/depth',
                'trades': '/api/v3/trades',
                'agg_trades': '/api/v3/aggTrades',
            },

            # 周期映射
            'interval_mapping': {
                '1min': '1m', '3min': '3m', '5min': '5m', '15min': '15m', '30min': '30m',
                '1hour': '1h', '2hour': '2h', '4hour': '4h', '6hour': '6h', '8hour': '8h', '12hour': '12h',
                'daily': '1d', 'D': '1d',
                'weekly': '1w', 'W': '1w',
                'monthly': '1M', 'M': '1M',
                # R275 补齐系统标准周期键（UDM/Period 传值），防静默回退日线
                '1': '1m', '5': '5m', '15': '15m', '30': '30m', '60': '60m',
                '1m': '1m', '5m': '5m', '15m': '15m', '30m': '30m', '60m': '60m',
                '1H': '1h', '1h': '1h'
            },

            # 限流配置（币安：1200次/分钟 = 20次/秒）
            'rate_limit_per_minute': 1200,
            'rate_limit_per_second': 20,

            # 重试配置
            'max_retries': 3,
            'retry_backoff_factor': 0.5,

            # 超时配置
            'timeout': 30,

            # 连接池配置
            'pool_connections': 10,
            'pool_maxsize': 10,

            # 缓存配置
            'cache_enabled': True,
            'cache_ttl': 60,  # 缓存1分钟

            # API密钥（可选，用于私有API）
            'api_key': '',
            'api_secret': '',
        }

        # 调用父类初始化（在BINANCE_CONFIG定义之后）
        super().__init__()

        # 合并配置
        self.DEFAULT_CONFIG.update(self.BINANCE_CONFIG)

        # 主要交易对
        self.major_symbols = [
            'BTCUSDT', 'ETHUSDT', 'BNBUSDT', 'ADAUSDT', 'XRPUSDT',
            'DOGEUSDT', 'DOTUSDT', 'UNIUSDT', 'LTCUSDT', 'LINKUSDT',
            'BCHUSDT', 'XLMUSDT', 'VETUSDT', 'ETCUSDT', 'THETAUSDT'
        ]

        # 交易对信息缓存
        self._exchange_info = None
        self._exchange_info_time = 0
        self._exchange_info_ttl = 3600  # 交易所信息缓存1小时

    def _get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        config = super()._get_default_config()
        config.update(self.BINANCE_CONFIG)
        return config

    def _get_default_headers(self) -> Dict[str, str]:
        """获取默认请求头"""
        headers = {
            'User-Agent': f'FactorWeave-Quant/{self.version}',
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        }

        # 如果有API密钥，添加到headers
        api_key = self.config.get('api_key', '')
        if api_key:
            headers['X-MBX-APIKEY'] = api_key

        return headers

    def _test_connection(self) -> bool:
        """测试连接"""
        try:
            # Ping测试
            ping_endpoint = self.config['api_endpoints']['ping']
            ping_response = self._request('GET', ping_endpoint, use_cache=False)

            if ping_response is None:
                return False

            # 获取服务器时间验证
            time_endpoint = self.config['api_endpoints']['time']
            time_response = self._request('GET', time_endpoint, use_cache=False)

            if time_response and 'serverTime' in time_response:
                server_time = time_response['serverTime']
                local_time = int(time.time() * 1000)
                time_diff = abs(server_time - local_time)

                # 时间差应小于5秒
                if time_diff > 5000:
                    self.logger.warning(f"服务器时间差异较大: {time_diff}ms")
                    return False

                self.logger.info(f"币安API连接成功，服务器时间: {server_time}")
                return True

            return False

        except Exception as e:
            self.logger.error(f"测试连接失败: {e}")
            return False

    def _sign_request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict] = None,
        data: Optional[Dict] = None
    ) -> Dict:
        """
        币安API请求签名

        币安签名规则：
        1. 所有参数按字母顺序排序
        2. 拼接成query string
        3. 使用HMAC-SHA256签名
        4. 添加timestamp和signature参数
        """
        if not self.config.get('api_secret'):
            return params or {}

        # 添加时间戳
        timestamp = int(time.time() * 1000)
        params = params or {}
        params['timestamp'] = timestamp

        # 构建签名字符串
        query_string = '&'.join(f"{k}={v}" for k, v in sorted(params.items()))

        # 生成签名
        signature = self._generate_signature(query_string, self.config['api_secret'])
        params['signature'] = signature

        return params

    def get_supported_asset_types(self) -> List[AssetType]:
        """获取支持的资产类型"""
        return [AssetType.CRYPTO]

    def get_supported_data_types(self) -> List[DataType]:
        """获取支持的数据类型"""
        return [
            DataType.HISTORICAL_KLINE,
            DataType.REAL_TIME_QUOTE,
            DataType.MARKET_DEPTH,
            DataType.TRADE_TICK
        ]

    def get_exchange_info(self, force_refresh: bool = False) -> Dict[str, Any]:
        """
        获取交易所信息

        Args:
            force_refresh: 是否强制刷新缓存

        Returns:
            Dict: 交易所信息
        """
        force_refresh = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(force_refresh, default=False)  # "false"/垃圾值不强制刷新
        try:
            # 检查缓存
            current_time = time.time()
            if not force_refresh and self._exchange_info:
                if 0 <= current_time - self._exchange_info_time < self._exchange_info_ttl:
                    return __import__('copy').deepcopy(self._exchange_info)

            # 获取交易所信息
            endpoint = self.config['api_endpoints']['exchange_info']
            response = self._request('GET', endpoint)

            if isinstance(response,dict) and isinstance(response.get('symbols'),list) and response.get('symbols') and not response.get('code'):
                self._exchange_info = __import__('copy').deepcopy(response)
                self._exchange_info_time = current_time
                self.last_error = None
                self.logger.info("获取币安交易所信息成功")
                return __import__('copy').deepcopy(response)
            self.last_error = f"binance_exchange_info_error:{response.get('code') if isinstance(response,dict) else type(response).__name__}"
            return {}

        except Exception as e:
            self.last_error = str(e)
            self.logger.error(f"获取交易所信息失败: {e}")
            return {}

    def get_symbol_list(self) -> pd.DataFrame:
        """获取交易对列表(身份唯一/规格校验:冲突拒绝,缺失精度None披露不填8)"""
        try:
            exchange_info = self.get_exchange_info()
            if not exchange_info or 'symbols' not in exchange_info:
                return _empty_error_df(self)

            import math as _m
            def _spec(v, positive=True):
                """规格:缺失->(None,'missing');bool/非有限/非正->(None,'invalid')"""
                if v is None or (isinstance(v, str) and not v.strip()):
                    return None, 'missing'
                if isinstance(v, bool):
                    return None, 'invalid'
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    return None, 'invalid'
                if not _m.isfinite(fv) or (fv <= 0 if positive else fv < 0):
                    return None, 'invalid'
                return fv, None
            def _prec(v):
                if v is None:
                    return None, 'missing'
                if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                    return None, 'invalid'
                return v, None
            def _finish(rows, bad, conflicts, missing_spec, invalid_spec, empty_msg):
                if conflicts:
                    _drop = set(conflicts)
                    rows = [r for r in rows if r['symbol'] not in _drop]
                if not rows:
                    self.last_error = empty_msg
                    return _empty_error_df(self)
                df = pd.DataFrame(rows)
                # 缺失规格保留None(object列),不被pandas转NaN/填0
                for _col in df.columns:
                    if any(r.get(_col) is None for r in rows):
                        df[_col] = pd.Series([r.get(_col) for r in rows],
                                             dtype=object, index=df.index)
                if bad or conflicts or missing_spec or invalid_spec:
                    df.attrs['degraded'] = True
                    df.attrs['partial'] = bool(bad or conflicts)
                    df.attrs['skipped_count'] = bad
                    df.attrs['conflict_symbols'] = sorted(conflicts)
                    df.attrs['missing_spec_count'] = missing_spec
                    df.attrs['invalid_spec_count'] = invalid_spec
                return df

            rows, seen, conflicts = [], {}, set()
            bad = missing_spec = invalid_spec = 0
            for symbol_info in exchange_info['symbols']:
                if not isinstance(symbol_info, dict):
                    bad += 1; continue
                if symbol_info.get('status') != 'TRADING':
                    continue
                symbol = symbol_info.get('symbol'); base = symbol_info.get('baseAsset')
                quote = symbol_info.get('quoteAsset')
                if not all(isinstance(x, str) and x.strip() for x in (symbol, base, quote)):
                    bad += 1; continue
                row = {'symbol': symbol.strip(), 'base_asset': base.strip(),
                       'quote_asset': quote.strip(), 'status': symbol_info.get('status', '')}
                for _f, _k in (('base_precision', 'baseAssetPrecision'),
                               ('quote_precision', 'quotePrecision')):
                    _v, _e = _prec(symbol_info.get(_k))
                    row[_f] = _v
                    missing_spec += _e == 'missing'; invalid_spec += _e == 'invalid'
                _perms = symbol_info.get('permissions')
                if isinstance(_perms, (list, tuple)) and all(isinstance(x, str) for x in _perms):
                    row['permissions'] = ','.join(_perms)
                elif _perms is None:
                    row['permissions'] = ''; missing_spec += 1
                else:
                    row['permissions'] = ''; invalid_spec += 1
                _prev = seen.get(row['symbol'])
                if _prev is not None:
                    if _prev != row:
                        conflicts.add(row['symbol'])
                    else:
                        bad += 1
                    continue
                seen[row['symbol']] = row; rows.append(row)
            df = _finish(rows, bad, conflicts, missing_spec, invalid_spec,
                         'binance_symbols_empty')
            if not df.empty:
                self.logger.info(f"获取币安交易对列表成功，共 {len(df)} 个交易对")
            return df
        except Exception as e:
            self.logger.error(f"获取交易对列表失败: {e}")
            return _empty_error_df(self)

    def get_kdata(
        self,
        symbol: str,
        interval: str = 'daily',
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        limit: int = 500
    ) -> pd.DataFrame:
        """
        获取K线数据

        Args:
            symbol: 交易对（如'BTCUSDT'）
            interval: 周期（daily, 1hour, 5min等）
            start_date: 开始日期
            end_date: 结束日期
            limit: 数据条数（最大1000）

        Returns:
            pd.DataFrame: K线数据
        """
        if not _valid_limit(limit):
            self.last_error = 'invalid_limit'
            return _empty_error_df(self, 'invalid_limit')
        try:
            # 转换周期
            interval_mapping = self.config.get('interval_mapping', {})
            binance_interval = interval_mapping.get(interval)
            if binance_interval is None:
                raise ValueError(f'unsupported_interval:{interval}')

            # 构建请求参数
            endpoint = self.config['api_endpoints']['klines']
            params = {
                'symbol': symbol.upper(),
                'interval': binance_interval,
                'limit': min(limit, 1000)  # 币安限制最大1000,超限attrs披露
            }

            # 添加时间范围
            if start_date:
                params['startTime'] = int(start_date.timestamp() * 1000)
            if end_date:
                params['endTime'] = int(end_date.timestamp() * 1000)

            # 发送请求
            response = self._request('GET', endpoint, params=params)

            if not response:
                return _empty_error_df(self)

            # 转换为DataFrame
            df = pd.DataFrame(response, columns=[
                'open_time', 'open', 'high', 'low', 'close', 'volume',
                'close_time', 'quote_volume', 'count', 'taker_buy_volume',
                'taker_buy_quote_volume', 'ignore'
            ])

            # 数据类型转换
            df['datetime'] = pd.to_datetime(df['open_time'], unit='ms')
            numeric_cols = ['open', 'high', 'low', 'close', 'volume', 'quote_volume']

            for col in numeric_cols:
                df[col] = pd.to_numeric(df[col], errors='coerce')

            # 设置索引
            df = df.set_index('datetime')

            # 选择主要列
            df = df[['open', 'high', 'low', 'close', 'volume', 'quote_volume', 'count']]

            from plugins.data_sources.crypto._kline_validation import validate_kline_df as _vk
            df = _vk(df, start_date, end_date, min(limit, 1000))
            if limit > 1000 and not df.empty:
                df.attrs.update({'partial': True, 'degraded': True, 'truncated': True,
                                 'requested_limit': limit, 'effective_limit': 1000})
            if df.empty:
                self.last_error = df.attrs.get('error','invalid_kline_rows'); return df
            self.logger.info(f"获取 {symbol} K线数据成功，共 {len(df)} 条记录")
            return df

        except Exception as e:
            self.logger.error(f"获取K线数据失败 {symbol}: {e}")
            return _empty_error_df(self)

    def get_24hr_ticker(self, symbol: Optional[str] = None) -> pd.DataFrame:
        """
        获取24小时价格变动统计

        Args:
            symbol: 交易对（可选，不指定则返回所有）

        Returns:
            pd.DataFrame: 24小时统计数据
        """
        try:
            endpoint = self.config['api_endpoints']['ticker_24hr']
            params = {}

            if symbol:
                params['symbol'] = symbol.upper()

            response = self._request('GET', endpoint, params=params)

            if not response:
                return _empty_error_df(self)

            # 确保数据是列表格式
            if isinstance(response, dict):
                response = [response]

            df = pd.DataFrame(response)

            if df.empty:
                return df

            # 选择主要列并重命名
            columns_mapping = {
                'symbol': 'symbol',
                'lastPrice': 'price',
                'priceChangePercent': 'pct_change',
                'priceChange': 'change',
                'volume': 'volume',
                'quoteVolume': 'quote_volume',
                'highPrice': 'high_24h',
                'lowPrice': 'low_24h',
                'openPrice': 'open_24h',
                'count': 'trade_count'
            }

            available_cols = {k: v for k, v in columns_mapping.items() if k in df.columns}
            df = df[list(available_cols.keys())].rename(columns=available_cols)

            # 数据类型转换
            numeric_cols = ['price', 'pct_change', 'change', 'volume', 'quote_volume',
                            'high_24h', 'low_24h', 'open_24h']

            for col in numeric_cols:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors='coerce')

            from plugins.data_sources.crypto._kline_validation import clean_ticker_df as _ct
            df = _ct(df, [symbol] if symbol else None)
            self.logger.info(f"获取24小时统计数据成功，共 {len(df)} 个交易对")
            return df

        except Exception as e:
            self.logger.error(f"获取24小时统计数据失败: {e}")
            return _empty_error_df(self)

    def get_real_time_price(self, symbols: Optional[List[str]] = None) -> pd.DataFrame:
        """
        获取实时价格

        Args:
            symbols: 交易对列表（可选）

        Returns:
            pd.DataFrame: 实时价格数据
        """
        try:
            from plugins.data_sources.crypto._kline_validation import validate_symbols_arg as _vsa, clean_ticker_df as _ct2
            symbols = _vsa(symbols)
            endpoint = self.config['api_endpoints']['ticker_price']
            params = {}
            if symbols:
                if len(symbols) == 1:
                    params['symbol'] = symbols[0].upper()
                else:
                    df = self.get_24hr_ticker()
                    return _ct2(df, symbols)

            response = self._request('GET', endpoint, params=params)

            if not response:
                return _empty_error_df(self)

            # 确保数据是列表格式
            if isinstance(response, dict):
                response = [response]

            df = pd.DataFrame(response)

            if df.empty:
                return df

            # 重命名列
            if 'price' in df.columns:
                df['price'] = pd.to_numeric(df['price'], errors='coerce')

            df = _ct2(df, symbols)

            self.logger.info(f"获取实时价格成功，共 {len(df)} 个交易对")
            return df

        except Exception as e:
            self.logger.error(f"获取实时价格失败: {e}")
            return _empty_error_df(self)

    def get_market_depth(self, symbol: str, limit: int = 100) -> Dict[str, Any]:
        """市场深度:limit请求前校验,盘口拒bool/交叉/乱序/重复,无时间戳stale_unknown。"""
        if not _valid_limit(limit):
            self.last_error = 'invalid_limit'
            return {'error': 'invalid_limit', 'degraded': True}
        if not isinstance(symbol, str) or not symbol.strip():
            self.last_error = 'invalid_symbol'
            return {'error': 'invalid_symbol', 'degraded': True}
        try:
            endpoint = self.config['api_endpoints']['depth']
            params = {'symbol': symbol.upper(), 'limit': min(limit, 5000)}
            response = self._request('GET', endpoint, params=params)
            if not isinstance(response, dict) or not response:
                self.last_error = getattr(self, 'last_error', None) or 'depth_unavailable'
                return {'error': self.last_error, 'degraded': True}
            for _k in ('symbol', 'product_id'):
                _v = response.get(_k)
                if _v is not None and str(_v).upper() != symbol.upper():
                    self.last_error = 'depth_identity_mismatch'
                    return {'error': self.last_error, 'degraded': True}
            def _side(_rows):
                if not isinstance(_rows, list) or not _rows:
                    raise ValueError('empty_side')
                _out = []
                for _row in _rows:
                    if not isinstance(_row, (list, tuple)) or len(_row) < 2:
                        raise ValueError('bad_level')
                    _p, _q = _row[0], _row[1]
                    if isinstance(_p, bool) or isinstance(_q, bool):
                        raise ValueError('bool_level')
                    _p, _q = float(_p), float(_q)
                    if not (_p == _p and abs(_p) != float('inf') and _p > 0
                            and _q == _q and abs(_q) != float('inf') and _q >= 0):
                        raise ValueError('nonfinite_level')
                    _out.append([_p, _q])
                return _out
            try:
                _bids = _side(response.get('bids')); _asks = _side(response.get('asks'))
            except (ValueError, TypeError) as e:
                self.last_error = f'depth_invalid:{e}'
                return {'error': self.last_error, 'degraded': True}
            _bp = [x[0] for x in _bids]; _ap = [x[0] for x in _asks]
            if (_bp != sorted(_bp, reverse=True) or _ap != sorted(_ap)
                    or len(set(_bp)) != len(_bp) or len(set(_ap)) != len(_ap)
                    or _bp[0] >= _ap[0]):
                self.last_error = 'depth_crossed_or_unordered'
                return {'error': self.last_error, 'degraded': True}
            from plugins.data_sources.crypto._kline_validation import (
                depth_alias_flags as _daf, valid_sequence_id as _vsi)
            _flags, _ts, _ts_conflict = _daf(
                response, ('timestamp', 'ts', 'time'))
            _id_vals = [response[_k] for _k in
                        ('lastUpdateId', 'last_update_id', 'update_id')
                        if response.get(_k) is not None]
            _ids = [_vsi(v) for v in _id_vals]
            _id_ok = bool(_ids) and all(v is not None for v in _ids) \
                and len(set(_ids)) == 1
            _partial = limit > 5000 or len(_bids) > limit or len(_asks) > limit
            depth_data = {
                'symbol': symbol.upper(), 'bids': _bids[:limit], 'asks': _asks[:limit],
                'last_update_id': _ids[0] if _id_ok else None,
                'sequence_status': 'ok' if _id_ok else (
                    'missing' if not _id_vals else 'invalid_or_conflict'),
                'timestamp': _ts, 'received_at': datetime.now().isoformat(),
                'stale': _flags['stale'], 'stale_unknown': _flags['stale_unknown'],
                'timestamp_status': _flags['timestamp_status'],
                'timestamp_age_seconds': _flags['timestamp_age_seconds'],
                'partial': _partial,
                'degraded': bool(_partial or _flags['degraded'] or not _id_ok),
            }
            self.logger.info(f"获取 {symbol} 市场深度成功")
            return depth_data
        except Exception as e:
            self.logger.error(f"获取市场深度失败 {symbol}: {e}")
            self.last_error = str(e)
            return {'error': self.last_error, 'degraded': True}

    def get_recent_trades(self, symbol: str, limit: int = 500) -> pd.DataFrame:
        """
        获取最近成交

        Args:
            symbol: 交易对
            limit: 数量（最大1000）

        Returns:
            pd.DataFrame: 成交数据
        """
        if not _valid_limit(limit):
            self.last_error = 'invalid_limit'
            return _empty_error_df(self, 'invalid_limit')
        try:
            endpoint = self.config['api_endpoints']['trades']
            params = {'symbol': symbol.upper(), 'limit': min(limit, 1000)}

            response = self._request('GET', endpoint, params=params)

            if not response or not isinstance(response, list):
                return _empty_error_df(self)

            df = pd.DataFrame(response)

            if df.empty or not {'time', 'price', 'qty'} <= set(df.columns):
                self.last_error = 'trades_missing_columns'
                return _empty_error_df(self)
            # 超limit切片标partial:请求limit>1000被钳、或返回行数>limit
            _truncated = limit > 1000 or len(df) > limit
            _returned = len(df)
            if len(df) > limit:
                df = df.head(limit).copy()
            _raw_time_max = pd.to_numeric(df['time'], errors='coerce').max()
            _time_bad = pd.to_numeric(df['time'], errors='coerce').isna().any()
            df['time'] = pd.to_datetime(df['time'], unit='ms', errors='coerce')
            df['price'] = pd.to_numeric(df['price'], errors='coerce')
            df['qty'] = pd.to_numeric(df['qty'], errors='coerce')
            _bad=~(np.isfinite(df['price'])&(df['price']>0)&np.isfinite(df['qty'])&(df['qty']>=0))
            if _bad.any():
                df=df[~_bad].copy(); df.attrs['partial']=True; df.attrs['dropped_nonfinite']=int(_bad.sum())
            if df.empty:
                return _empty_error_df(self)
            if _truncated:
                df.attrs['partial'] = True
                df.attrs['truncated'] = True
                df.attrs['requested_limit'] = limit
                df.attrs['returned_rows'] = _returned
            # 成交时间新鲜度与depth同口径:未来>5s/最新成交超龄60s/
            # 无戳不可解析标stale/degraded
            from plugins.data_sources.crypto._kline_validation import (
                depth_timestamp_flags as _dtf_trades)
            _flags = _dtf_trades(
                None if _time_bad or _raw_time_max != _raw_time_max
                else float(_raw_time_max))
            df.attrs.update({
                'stale': _flags['stale'],
                'stale_unknown': _flags['stale_unknown'],
                'timestamp_status': _flags['timestamp_status'],
                'timestamp_age_seconds': _flags['timestamp_age_seconds'],
            })
            if _flags['degraded'] or df.attrs.get('partial'):
                df.attrs['degraded'] = True

            self.logger.info(f"获取 {symbol} 最近成交成功，共 {len(df)} 条")
            return df

        except Exception as e:
            self.logger.error(f"获取最近成交失败 {symbol}: {e}")
            return _empty_error_df(self)

    def fetch_data(
        self,
        symbol: str,
        data_type: str,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        **kwargs
    ) -> Any:
        """
        通用数据获取接口

        Args:
            symbol: 交易对
            data_type: 数据类型（kline, realtime, depth, trades等）
            start_date: 开始日期
            end_date: 结束日期
            **kwargs: 其他参数

        Returns:
            Any: 数据（DataFrame或Dict）
        """
        try:
            if data_type in ['kline', 'historical_kline']:
                return self.get_kdata(
                    symbol=symbol,
                    interval=kwargs.get('interval', 'daily'),
                    start_date=start_date,
                    end_date=end_date,
                    limit=kwargs.get('limit', 500)
                )

            elif data_type in ['realtime', 'real_time_quote']:
                symbols = kwargs.get('symbols', [symbol])
                return self.get_real_time_price(symbols)

            elif data_type == '24hr_ticker':
                return self.get_24hr_ticker(symbol)

            elif data_type in ['depth', 'market_depth']:
                return self.get_market_depth(symbol, kwargs.get('limit', 100))

            elif data_type == 'trades':
                return self.get_recent_trades(symbol, kwargs.get('limit', 500))

            elif data_type == 'symbol_list':
                return self.get_symbol_list()

            else:
                raise ValueError(f"不支持的数据类型: {data_type}")

        except Exception as e:
            self.logger.error(f"获取数据失败 {symbol} ({data_type}): {e}")
            return None

    def get_statistics(self) -> Dict[str, Any]:
        """获取统计信息"""
        return {
            'total_requests': self._stats['total_requests'],
            'failed_requests': self._stats['failed_requests'],
            'success_rate': (None if self._stats['total_requests'] == 0 else
                1.0 - self._stats['failed_requests'] / self._stats['total_requests']),
            'avg_response_time': self._stats['average_response_time'],
            'last_update': self._stats.get('last_request_time'),
            'health_score': self._health_score,
            'major_symbols': self.major_symbols[:10],
            'api_status': 'connected' if self.is_connected() else 'disconnected',
            'plugin_state': self.plugin_state.value if hasattr(self, 'plugin_state') else 'unknown'
        }


# 插件工厂函数
def create_plugin() -> BinancePlugin:
    """创建插件实例"""
    return BinancePlugin()


# 插件元数据
PLUGIN_METADATA = {
    "name": "Binance加密货币数据源",
    "version": "2.0.0",
    "description": "提供币安交易所数字货币实时和历史数据，生产级实现",
    "author": "FactorWeave-Quant 开发团队",
    "plugin_type": "data_source_crypto",
    "asset_types": ["crypto"],
    "data_types": ["historical_kline", "real_time_quote", "market_depth", "trade_tick"],
    "exchanges": ["binance"],
    "production_ready": True,
    "features": [
        "async_initialization",
        "connection_pool",
        "rate_limiting",
        "intelligent_retry",
        "lru_cache",
        "health_check",
        "circuit_breaker"
    ]
}
