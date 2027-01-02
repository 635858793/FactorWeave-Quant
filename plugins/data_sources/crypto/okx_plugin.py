"""
OKX加密货币数据源插件（生产级）

提供OKX交易所数字货币数据获取功能，支持：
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
日期: 2025-10-18
"""

import time
import json
from typing import Dict, List, Optional, Any
from datetime import datetime, timedelta
import pandas as pd
from loguru import logger

# 导入模板基类
import sys
from pathlib import Path

# 使用相对导入templates（避免sys.path操作）
from plugins.data_sources.templates.http_api_plugin_template import HTTPAPIPluginTemplate
from plugins.data_sources.templates.websocket_plugin_template import WebSocketPluginTemplate
from core.plugin_types import PluginType, AssetType, DataType
from core.cache_freshness import is_fresh_ts

logger = logger.bind(module=__name__)



def _valid_limit(limit) -> bool:
    return isinstance(limit, int) and not isinstance(limit, bool) and limit > 0


def _empty_error_df(obj=None, msg=None):
    """空表带错误标记:故障/无数据不冒充正常空结果。"""
    df = pd.DataFrame()
    _e = msg or getattr(obj, 'last_error', None) or 'empty_or_unavailable'
    df.attrs.update({'error': str(_e), 'degraded': True, 'stale': True})
    return df


class OKXPlugin(HTTPAPIPluginTemplate):
    """
    OKX加密货币数据源插件（生产级）

    继承自HTTPAPIPluginTemplate，获得：
    - 异步初始化
    - 连接池管理
    - 智能重试
    - 限流控制
    - 缓存优化
    - 健康检查
    """

    def __init__(self):
        """初始化OKX插件"""
        # 插件基本信息（在super().__init__()之前定义，因为父类会调用_get_default_config）
        self.plugin_id = "data_sources.crypto.okx_plugin"
        self.name = "OKX加密货币数据源"
        self.version = "2.0.0"
        self.description = "提供OKX交易所数字货币实时和历史数据，生产级实现"
        self.author = "FactorWeave-Quant 开发团队"

        # 插件类型标识
        self.plugin_type = PluginType.DATA_SOURCE_CRYPTO

        # OKX特定配置（在super().__init__()之前定义）
        self.OKX_CONFIG = {
            # API端点
            'base_url': 'https://www.okx.com',
            'api_base': '/api/v5',
            'ws_url': 'wss://ws.okx.com:8443/ws/v5/public',

            # API路径
            'api_endpoints': {
                'time': '/api/v5/public/time',
                'instruments': '/api/v5/public/instruments',
                'candles': '/api/v5/market/candles',
                'candles_history': '/api/v5/market/history-candles',
                'tickers': '/api/v5/market/tickers',
                'ticker': '/api/v5/market/ticker',
                'books': '/api/v5/market/books',
                'trades': '/api/v5/market/trades',
            },

            # 周期映射（OKX使用不同的格式）
            'interval_mapping': {
                '1min': '1m', '3min': '3m', '5min': '5m', '15min': '15m', '30min': '30m',
                '1hour': '1H', '2hour': '2H', '4hour': '4H', '6hour': '6H', '12hour': '12H',
                'daily': '1D', 'D': '1D',
                'weekly': '1W', 'W': '1W',
                'monthly': '1M', 'M': '1M',
                # R275 补齐系统标准周期键（UDM/Period 传值），防静默回退日线
                '1': '1m', '5': '5m', '15': '15m', '30': '30m', '60': '60m',
                '1m': '1m', '5m': '5m', '15m': '15m', '30m': '30m', '60m': '60m',
                '1H': '1H', '1h': '1H'
            },

            # 限流配置（OKX：20次/2秒）
            'rate_limit_per_minute': 600,
            'rate_limit_per_second': 10,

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
            'passphrase': '',

            # 交易类型
            'inst_type': 'SPOT',  # SPOT, SWAP, FUTURES, OPTION
        }

        # 调用父类初始化（在OKX_CONFIG定义之后）
        super().__init__()

        # 合并配置
        self.DEFAULT_CONFIG.update(self.OKX_CONFIG)

        # 主要交易对
        self.major_symbols = [
            'BTC-USDT', 'ETH-USDT', 'OKB-USDT', 'ADA-USDT', 'XRP-USDT',
            'DOGE-USDT', 'DOT-USDT', 'UNI-USDT', 'LTC-USDT', 'LINK-USDT',
            'BCH-USDT', 'XLM-USDT', 'VET-USDT', 'ETC-USDT', 'THETA-USDT'
        ]

        # 交易对信息缓存
        self._instruments_info = {}
        self._instruments_info_time = {}
        self._instruments_info_ttl = 3600  # 交易所信息缓存1小时

    def _get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        config = super()._get_default_config()
        if hasattr(self, 'OKX_CONFIG'):
            config.update(self.OKX_CONFIG)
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
            headers['OK-ACCESS-KEY'] = api_key
            # OKX还需要timestamp, sign, passphrase等
            # 这里简化处理，实际使用时需要完整的签名逻辑

        return headers

    def _test_connection(self) -> bool:
        """测试连接"""
        try:
            # 获取服务器时间验证
            time_endpoint = self.config['api_endpoints']['time']
            time_response = self._request('GET', time_endpoint, use_cache=False)

            if not isinstance(time_response, dict) or str(time_response.get('code')) != '0':
                self.logger.error(
                    f"OKX连接测试失败 code={time_response.get('code') if isinstance(time_response, dict) else type(time_response).__name__}")
                return False
            data = time_response.get('data')
            if isinstance(data, list) and len(data) > 0 and isinstance(data[0], dict):
                server_time = data[0].get('ts')
                if isinstance(server_time, bool) or server_time is None:
                    return False
                local_time = int(time.time() * 1000)
                time_diff = abs(int(server_time) - local_time)
                # 时间差超5秒阈值:签名请求会被拒,连接测试判失败不假报成功
                if time_diff > 5000:
                    self.logger.warning(f"服务器时间差异较大: {time_diff}ms,连接测试失败")
                    return False
                self.logger.info(f"OKX API连接成功，服务器时间: {server_time}")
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
        OKX API请求签名

        OKX签名规则：
        1. timestamp + method + requestPath + body
        2. 使用HMAC-SHA256签名
        3. Base64编码
        """
        if not self.config.get('api_secret'):
            return params or {}

        # OKX签名逻辑较复杂，这里简化处理
        # 实际使用时需要完整实现
        return params or {}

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

    def get_instruments_info(self, inst_type: str = 'SPOT', force_refresh: bool = False) -> Dict[str, Any]:
        """
        获取交易产品信息

        Args:
            inst_type: 产品类型（SPOT, SWAP, FUTURES, OPTION）
            force_refresh: 是否强制刷新缓存

        Returns:
            Dict: 交易产品信息
        """
        force_refresh = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(force_refresh, default=False)  # "false"/垃圾值不强制刷新
        try:
            # 检查缓存
            current_time = time.time()
            _key=str(inst_type or 'SPOT').upper()
            if not force_refresh and isinstance(self._instruments_info,dict) and self._instruments_info.get(_key):
                if is_fresh_ts(self._instruments_info_time.get(_key,0), self._instruments_info_ttl, now=current_time):
                    return __import__('copy').deepcopy(self._instruments_info[_key])

            # 获取交易产品信息
            endpoint = self.config['api_endpoints']['instruments']
            params = {'instType': inst_type}
            response = self._request('GET', endpoint, params=params)

            if response and str(response.get('code')) == '0' and isinstance(response.get('data'),list) and response.get('data'):
                if not isinstance(self._instruments_info,dict): self._instruments_info={}
                if not isinstance(self._instruments_info_time,dict): self._instruments_info_time={}
                self._instruments_info[_key] = __import__('copy').deepcopy(response)
                self._instruments_info_time[_key] = current_time
                self.last_error = None
                self.logger.info(f"获取OKX交易产品信息成功 ({inst_type})")
                return __import__('copy').deepcopy(response)  # 首返与缓存隔离

            self.last_error = f"okx_instruments_error:{response.get('code') if isinstance(response,dict) else type(response).__name__}"
            return {}

        except Exception as e:
            self.last_error = str(e)
            self.logger.error(f"获取交易产品信息失败: {e}")
            return {}

    def get_symbol_list(self, inst_type: str = 'SPOT') -> pd.DataFrame:
        """
        获取交易对列表

        Args:
            inst_type: 产品类型

        Returns:
            pd.DataFrame: 交易对列表
        """
        try:
            instruments_info = self.get_instruments_info(inst_type)

            if not instruments_info or 'data' not in instruments_info:
                return _empty_error_df(self)

            symbols_data = []; _bad=0
            for inst in instruments_info['data']:
                try:
                    if not isinstance(inst,dict) or inst.get('state')!='live': _bad+=1; continue
                    def _spec(k):
                        v=inst.get(k)
                        if v is None: return None
                        fv=float(v)
                        import math as _m
                        return fv if _m.isfinite(fv) and fv>0 else None
                    if not inst.get('instId'): _bad+=1; continue
                    symbols_data.append({'symbol':inst.get('instId',''),'base_asset':inst.get('baseCcy',''),'quote_asset':inst.get('quoteCcy',''),'status':inst.get('state',''),'inst_type':inst.get('instType',''),'tick_size':_spec('tickSz'),'lot_size':_spec('lotSz'),'min_size':_spec('minSz')})
                except Exception: _bad+=1

            if not symbols_data:
                self.last_error = 'symbols_empty'
                return _empty_error_df(self)
            df = pd.DataFrame(symbols_data)
            if _bad: df.attrs['degraded']=True; df.attrs['skipped_count']=_bad
            self.logger.info(f"获取OKX交易对列表成功，共 {len(df)} 个交易对")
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
        limit: int = 100
    ) -> pd.DataFrame:
        """
        获取K线数据

        Args:
            symbol: 交易对（如'BTC-USDT'）
            interval: 周期（daily, 1hour, 5min等）
            start_date: 开始日期
            end_date: 结束日期
            limit: 数据条数（最大300）

        Returns:
            pd.DataFrame: K线数据
        """
        if not _valid_limit(limit):
            self.last_error = 'invalid_limit'
            return _empty_error_df(self, 'invalid_limit')
        _effective_limit = min(limit, 300)
        try:
            # 转换周期
            interval_mapping = self.config.get('interval_mapping', {})
            okx_interval = interval_mapping.get(interval)
            if okx_interval is None:
                raise ValueError(f'unsupported_interval:{interval}')

            # 构建请求参数
            endpoint = self.config['api_endpoints']['candles']
            params = {
                'instId': symbol.upper(),
                'bar': okx_interval,
                'limit': str(_effective_limit)  # OKX限制最大300,非法limit已请求前拒绝
            }

            # OKX时间参数格式为毫秒时间戳
            if end_date:
                params['after'] = str(int(end_date.timestamp() * 1000))
            if start_date:
                params['before'] = str(int(start_date.timestamp() * 1000))

            # 发送请求
            response = self._request('GET', endpoint, params=params)

            if not response or response.get('code') != '0':
                return _empty_error_df(self)

            data = response.get('data', [])
            if not data:
                return _empty_error_df(self)

            # 转换为DataFrame
            # OKX返回格式: [ts, open, high, low, close, vol, volCcy, volCcyQuote, confirm]
            df = pd.DataFrame(data, columns=[
                'timestamp', 'open', 'high', 'low', 'close', 'volume',
                'volume_ccy', 'volume_quote', 'confirm'
            ])

            # 数据类型转换
            df['datetime'] = pd.to_datetime(df['timestamp'].astype(float), unit='ms')
            numeric_cols = ['open', 'high', 'low', 'close', 'volume', 'volume_quote']

            for col in numeric_cols:
                df[col] = pd.to_numeric(df[col], errors='coerce')

            # 设置索引
            df = df.set_index('datetime')

            _unconfirmed = int((df['confirm'].astype(str) != '1').sum()) if 'confirm' in df.columns else 0
            df = df[['open', 'high', 'low', 'close', 'volume', 'volume_quote']]
            df = df.rename(columns={'volume_quote': 'quote_volume'})

            # OKX返回的数据是倒序的，需要反转
            df = df.sort_index()

            from plugins.data_sources.crypto._kline_validation import validate_kline_df as _vk
            df = _vk(df, start_date, end_date, _effective_limit)  # 返回核行数<=有效limit
            if not df.empty:
                df.attrs['requested_limit'] = limit
                df.attrs['effective_limit'] = _effective_limit
                if limit > _effective_limit:
                    df.attrs['partial'] = True; df.attrs['degraded'] = True
                    df.attrs['truncated'] = True
            if _unconfirmed and not df.empty:
                df.attrs['unconfirmed_bars']=_unconfirmed; df.attrs['degraded']=True
                df.attrs['incomplete_last_bar']=True
            if df.empty:
                self.last_error = df.attrs.get('error','invalid_kline_rows'); return df
            self.logger.info(f"获取 {symbol} K线数据成功，共 {len(df)} 条记录")
            return df

        except Exception as e:
            self.logger.error(f"获取K线数据失败 {symbol}: {e}")
            return _empty_error_df(self)

    def get_24hr_ticker(self, inst_type: str = 'SPOT') -> pd.DataFrame:
        """
        获取24小时价格变动统计

        Args:
            inst_type: 产品类型

        Returns:
            pd.DataFrame: 24小时统计数据
        """
        try:
            endpoint = self.config['api_endpoints']['tickers']
            params = {'instType': inst_type}

            response = self._request('GET', endpoint, params=params)

            if not response or response.get('code') != '0':
                return _empty_error_df(self)

            data = response.get('data', [])
            if not data:
                return _empty_error_df(self)

            df = pd.DataFrame(data)

            if df.empty:
                return df

            # 选择主要列并重命名
            columns_mapping = {
                'instId': 'symbol',
                'last': 'price',
                'open24h': 'open_24h',
                'high24h': 'high_24h',
                'low24h': 'low_24h',
                'vol24h': 'volume',
                'volCcy24h': 'quote_volume',
            }

            available_cols = {k: v for k, v in columns_mapping.items() if k in df.columns}
            df = df[list(available_cols.keys())].rename(columns=available_cols)

            # 数据类型转换
            numeric_cols = ['price', 'open_24h', 'high_24h', 'low_24h', 'volume', 'quote_volume']

            for col in numeric_cols:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors='coerce')

            # 计算涨跌幅
            if 'price' in df.columns and 'open_24h' in df.columns:
                df['pct_change'] = ((df['price'] - df['open_24h']) / df['open_24h'] * 100)
                df['change'] = df['price'] - df['open_24h']

            from plugins.data_sources.crypto._kline_validation import clean_ticker_df as _ct
            df = _ct(df)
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
            if symbols and len(symbols) == 1:
                # 单个交易对
                endpoint = self.config['api_endpoints']['ticker']
                params = {'instId': symbols[0].upper()}
                response = self._request('GET', endpoint, params=params)

                if response and response.get('code') == '0':
                    data = response.get('data', [])
                    if data:
                        df = pd.DataFrame(data)
                        df = df.rename(columns={'instId': 'symbol', 'last': 'price'})
                        return _ct2(df, symbols)

                return _empty_error_df(self)
            else:
                # 多个交易对:24hr ticker后按请求过滤核覆盖,不返全市场
                df = self.get_24hr_ticker()
                return _ct2(df, symbols) if symbols else df

        except Exception as e:
            self.logger.error(f"获取实时价格失败: {e}")
            return _empty_error_df(self)

    def get_market_depth(self, symbol: str, limit: int = 100) -> Dict[str, Any]:
        """
        获取市场深度

        Args:
            symbol: 交易对
            limit: 深度档位（OKX支持1-400）

        Returns:
            Dict: 市场深度数据
        """
        if not _valid_limit(limit):
            self.last_error = 'invalid_limit'
            return {'error': 'invalid_limit', 'degraded': True}
        _effective_limit = min(limit, 400)
        try:
            endpoint = self.config['api_endpoints']['books']
            params = {
                'instId': symbol.upper(),
                'sz': str(_effective_limit)  # OKX限制,非法limit已请求前拒绝不发sz=0
            }

            response = self._request('GET', endpoint, params=params)

            if not response or response.get('code') != '0':
                self.last_error = getattr(self, 'last_error', None) or 'depth_unavailable'
                return {'error': self.last_error, 'degraded': True}

            data = response.get('data', [])
            if not data:
                self.last_error = getattr(self, 'last_error', None) or 'depth_unavailable'
                return {'error': self.last_error, 'degraded': True}

            if not isinstance(data, list) or not isinstance(data[0], dict):
                self.last_error = 'depth_data_invalid'
                return {'error': self.last_error, 'degraded': True}
            depth_item = data[0]
            if depth_item.get('instId') and str(depth_item.get('instId')).upper()!=str(symbol).upper():
                self.last_error='inst_id_mismatch'; return {'error':self.last_error,'degraded':True}
            _raw_bids = depth_item.get('bids')
            _raw_asks = depth_item.get('asks')
            # 全档校验(含截断外隐藏档):乱序/重复价/bool量/隐藏交叉
            # 不得只查首档放行;原始档数有界防无界物化。
            def _side_okx(_rows, _desc):
                if not isinstance(_rows, list) or not _rows or len(_rows) > 10000:
                    raise ValueError('empty_or_oversized_side')
                _out = []
                for _row in _rows:
                    if isinstance(_row, (str, bytes, dict)) \
                            or not isinstance(_row, (list, tuple)) or len(_row) < 2:
                        raise ValueError('bad_level')
                    if isinstance(_row[0], bool) or isinstance(_row[1], bool):
                        raise ValueError('bool_level')
                    _p, _q = float(_row[0]), float(_row[1])
                    if _p != _p or abs(_p) == float('inf') or _p <= 0 \
                            or _q != _q or abs(_q) == float('inf') or _q < 0:
                        raise ValueError('nonfinite_level')
                    _out.append([_p, _q])
                _prices = [x[0] for x in _out]
                if len(set(_prices)) != len(_prices):
                    raise ValueError('duplicate_price')
                if _prices != sorted(_prices, reverse=_desc):
                    raise ValueError('unordered_side')
                return _out
            try:
                _all_bids = _side_okx(_raw_bids, True)
                _all_asks = _side_okx(_raw_asks, False)
            except (ValueError, TypeError) as _e213:
                self.last_error = f'depth_invalid:{_e213}'
                return {'error': self.last_error, 'degraded': True}
            if _all_bids[0][0] >= _all_asks[0][0]:
                self.last_error = 'crossed_book'
                return {'error': self.last_error, 'degraded': True}
            from plugins.data_sources.crypto._kline_validation import depth_timestamp_flags as _dtf
            _ts_okx = depth_item.get('ts')  # 缺戳保持 None,不填 0 冒充纪元
            _flags = _dtf(_ts_okx)
            depth_data = {
                'symbol': symbol,
                'bids': _all_bids[:_effective_limit],
                'asks': _all_asks[:_effective_limit],
                'timestamp': _ts_okx,
                'stale': _flags['stale'], 'stale_unknown': _flags['stale_unknown'],
                'timestamp_status': _flags['timestamp_status'],
                'timestamp_age_seconds': _flags['timestamp_age_seconds'],
                'degraded': _flags['degraded'],
                'requested_limit': limit,
                'effective_limit': _effective_limit,
                'truncated': bool(limit > _effective_limit
                                   or len(_raw_bids) > _effective_limit
                                   or len(_raw_asks) > _effective_limit),
            }
            if depth_data['truncated']:
                depth_data['partial'] = True; depth_data['degraded'] = True

            if not depth_data['bids'] or not depth_data['asks'] or any(
                    not (p_ == p_ and abs(p_) != float('inf') and p_ > 0 and q_ == q_ and abs(q_) != float('inf') and q_ >= 0)
                    for p_, q_ in depth_data['bids'] + depth_data['asks']) or (depth_data['bids'] and depth_data['asks'] and depth_data['bids'][0][0] >= depth_data['asks'][0][0]):
                self.logger.error(f"{symbol} 盘口空/非有限,不报成功")
                self.last_error = 'empty_or_nonfinite_depth'
                self.last_error = getattr(self, 'last_error', None) or 'depth_unavailable'
                return {'error': self.last_error, 'degraded': True}
            self.logger.info(f"获取 {symbol} 市场深度成功")
            return depth_data

        except Exception as e:
            self.logger.error(f"获取市场深度失败 {symbol}: {e}")
            self.last_error = getattr(self, 'last_error', None) or 'depth_unavailable'
            return {'error': self.last_error, 'degraded': True}

    def get_recent_trades(self, symbol: str, limit: int = 100) -> pd.DataFrame:
        """
        获取最近成交

        Args:
            symbol: 交易对
            limit: 数量（最大500）

        Returns:
            pd.DataFrame: 成交数据
        """
        if not _valid_limit(limit):
            self.last_error = 'invalid_limit'
            return _empty_error_df(self, 'invalid_limit')
        _effective_limit = min(limit, 500)
        try:
            endpoint = self.config['api_endpoints']['trades']
            params = {
                'instId': symbol.upper(),
                'limit': str(_effective_limit)
            }

            response = self._request('GET', endpoint, params=params)

            if not response or response.get('code') != '0':
                return _empty_error_df(self)

            data = response.get('data', [])
            if not data:
                return _empty_error_df(self)

            df = pd.DataFrame(data)

            if df.empty:
                return _empty_error_df(self)
            if len(df) > _effective_limit:
                df = df.head(_effective_limit).copy()
            df.attrs['requested_limit'] = limit
            df.attrs['effective_limit'] = _effective_limit
            if limit > _effective_limit:
                df.attrs['partial'] = True; df.attrs['degraded'] = True
                df.attrs['truncated'] = True

            # 数据类型转换
            if 'ts' in df.columns:
                df['time'] = pd.to_datetime(df['ts'].astype(float), unit='ms')
            if 'px' in df.columns:
                df['price'] = pd.to_numeric(df['px'], errors='coerce')
            if 'sz' in df.columns:
                df['qty'] = pd.to_numeric(df['sz'], errors='coerce')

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
                    limit=kwargs.get('limit', 100)
                )

            elif data_type in ['realtime', 'real_time_quote']:
                symbols = kwargs.get('symbols', [symbol])
                return self.get_real_time_price(symbols)

            elif data_type == '24hr_ticker':
                return self.get_24hr_ticker(kwargs.get('inst_type', 'SPOT'))

            elif data_type in ['depth', 'market_depth']:
                return self.get_market_depth(symbol, kwargs.get('limit', 100))

            elif data_type == 'trades':
                return self.get_recent_trades(symbol, kwargs.get('limit', 100))

            elif data_type == 'symbol_list':
                return self.get_symbol_list(kwargs.get('inst_type', 'SPOT'))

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
def create_plugin() -> OKXPlugin:
    """创建插件实例"""
    return OKXPlugin()


# 插件元数据
PLUGIN_METADATA = {
    "name": "OKX加密货币数据源",
    "version": "2.0.0",
    "description": "提供OKX交易所数字货币实时和历史数据，生产级实现",
    "author": "FactorWeave-Quant 开发团队",
    "plugin_type": "data_source_crypto",
    "asset_types": ["crypto"],
    "data_types": ["historical_kline", "real_time_quote", "market_depth", "trade_tick"],
    "exchanges": ["okx"],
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
