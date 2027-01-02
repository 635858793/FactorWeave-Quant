"""
Coinbase加密货币数据源插件（生产级）

提供Coinbase交易所数字货币数据获取功能，支持：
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
- 智能限流（10次/秒）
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


class CoinbasePlugin(HTTPAPIPluginTemplate):
    """
    Coinbase加密货币数据源插件（生产级）

    继承自HTTPAPIPluginTemplate，获得：
    - 异步初始化
    - 连接池管理
    - 智能重试
    - 限流控制
    - 缓存优化
    - 健康检查
    """

    def __init__(self):
        """初始化Coinbase插件"""
        # 插件基本信息（在super().__init__()之前定义，因为父类会调用_get_default_config）
        self.plugin_id = "data_sources.crypto.coinbase_plugin"
        self.name = "Coinbase加密货币数据源"
        self.version = "2.0.0"
        self.description = "提供Coinbase交易所数字货币实时和历史数据，生产级实现"
        self.author = "FactorWeave-Quant 开发团队"

        # 插件类型标识
        self.plugin_type = PluginType.DATA_SOURCE_CRYPTO

        # Coinbase特定配置（在super().__init__()之前定义）
        self.COINBASE_CONFIG = {
            # API端点
            'base_url': 'https://api.exchange.coinbase.com',
            'ws_url': 'wss://ws-feed.exchange.coinbase.com',

            # API路径
            'api_endpoints': {
                'time': '/time',
                'products': '/products',
                'candles': '/products/{product_id}/candles',
                'ticker': '/products/{product_id}/ticker',
                'stats': '/products/{product_id}/stats',
                'book': '/products/{product_id}/book',
                'trades': '/products/{product_id}/trades',
            },

            # 周期映射（Coinbase使用秒为单位）
            'interval_mapping': {
                '1min': 60, '5min': 300, '15min': 900, '30min': 1800,
                '1hour': 3600, '6hour': 21600,
                'daily': 86400, 'D': 86400,
                # R275 补齐系统标准周期键（UDM/Period 传值），防静默回退日线
                '1': 60, '5': 300, '15': 900, '30': 1800, '60': 3600,
                '1m': 60, '5m': 300, '15m': 900, '30m': 1800, '60m': 3600,
                '1H': 3600, '1h': 3600,
            },

            # 限流配置（Coinbase：10次/秒 公共端点）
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
        }

        # 调用父类初始化（在COINBASE_CONFIG定义之后）
        super().__init__()

        # 合并配置
        self.DEFAULT_CONFIG.update(self.COINBASE_CONFIG)

        # 主要交易对（Coinbase使用格式: BTC-USD）
        self.major_symbols = [
            'BTC-USD', 'ETH-USD', 'LTC-USD', 'BCH-USD', 'XRP-USD',
            'ADA-USD', 'DOT-USD', 'LINK-USD', 'UNI-USD', 'DOGE-USD',
            'XLM-USD', 'AAVE-USD', 'COMP-USD', 'ALGO-USD', 'ATOM-USD'
        ]

        # 交易对信息缓存
        self._products_info = None
        self._products_info_time = 0
        self._products_info_ttl = 3600  # 交易所信息缓存1小时

    def _get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        config = super()._get_default_config()
        if hasattr(self, 'COINBASE_CONFIG'):
            config.update(self.COINBASE_CONFIG)
        return config

    def _get_default_headers(self) -> Dict[str, str]:
        """获取默认请求头"""
        headers = {
            'User-Agent': f'FactorWeave-Quant/{self.version}',
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        }

        # 如果有API密钥，添加到headers
        # Coinbase需要CB-ACCESS-KEY, CB-ACCESS-SIGN, CB-ACCESS-TIMESTAMP, CB-ACCESS-PASSPHRASE
        # 这里简化处理，实际使用时需要完整的签名逻辑

        return headers

    def _test_connection(self) -> bool:
        """测试连接"""
        try:
            # 获取服务器时间验证
            time_endpoint = self.config['api_endpoints']['time']
            time_response = self._request('GET', time_endpoint, use_cache=False)

            if time_response and time_response.get('iso'):
                from datetime import datetime as _dt, timezone as _tz
                _st=_dt.fromisoformat(str(time_response['iso']).replace('Z','+00:00'))
                if abs((_dt.now(_tz.utc)-_st).total_seconds())>30:
                    self.logger.warning("Coinbase服务器时间偏差过大"); return False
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
        Coinbase API请求签名

        Coinbase签名规则：
        1. timestamp + method + requestPath + body
        2. 使用HMAC-SHA256签名
        3. Base64编码
        """
        if not self.config.get('api_secret'):
            return params or {}

        # Coinbase签名逻辑较复杂，这里简化处理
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

    def get_products_info(self, force_refresh: bool = False) -> List[Dict]:
        """
        获取交易产品信息

        Args:
            force_refresh: 是否强制刷新缓存

        Returns:
            List[Dict]: 交易产品信息列表
        """
        force_refresh = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(force_refresh, default=False)  # "false"/垃圾值不强制刷新
        try:
            # 检查缓存
            current_time = time.time()
            if not force_refresh and self._products_info:
                if is_fresh_ts(self._products_info_time, self._products_info_ttl, now=current_time):
                    return __import__('copy').deepcopy(self._products_info)

            # 获取交易产品信息
            endpoint = self.config['api_endpoints']['products']
            response = self._request('GET', endpoint)

            if response and isinstance(response, list):
                self.last_error=None
                self._products_info = __import__('copy').deepcopy(response)
                self._products_info_time = current_time
                self.logger.info(f"获取Coinbase交易产品信息成功，共 {len(response)} 个")
                return __import__('copy').deepcopy(response)  # 首返与缓存隔离

            self.last_error=f"coinbase_products_error:{type(response).__name__}"
            return []

        except Exception as e:
            self.last_error=str(e)
            self.logger.error(f"获取交易产品信息失败: {e}")
            return []

    def get_symbol_list(self) -> pd.DataFrame:
        """获取交易对列表(身份唯一/规格校验:冲突拒绝,缺失规格None披露不填0)"""
        try:
            products_info = self.get_products_info()
            if not products_info:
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
            for product in products_info:
                if not isinstance(product, dict):
                    bad += 1; continue
                if product.get('status') != 'online' or __import__(
                        'core.bool_parsing', fromlist=['strict_bool']).strict_bool(
                        product.get('trading_disabled', False)):
                    continue
                symbol = product.get('id'); base = product.get('base_currency')
                quote = product.get('quote_currency')
                if not all(isinstance(x, str) and x.strip() for x in (symbol, base, quote)):
                    bad += 1; continue
                row = {'symbol': symbol.strip(), 'base_asset': base.strip(),
                       'quote_asset': quote.strip(), 'status': product.get('status', '')}
                for _f in ('base_min_size', 'base_max_size', 'quote_increment', 'base_increment'):
                    _v, _e = _spec(product.get(_f))
                    row[_f] = _v
                    missing_spec += _e == 'missing'; invalid_spec += _e == 'invalid'
                _prev = seen.get(row['symbol'])
                if _prev is not None:
                    if _prev != row:
                        conflicts.add(row['symbol'])
                    else:
                        bad += 1  # 完全重复行去重披露
                    continue
                seen[row['symbol']] = row; rows.append(row)
            df = _finish(rows, bad, conflicts, missing_spec, invalid_spec, 'symbols_empty')
            if not df.empty:
                self.logger.info(f"获取Coinbase交易对列表成功，共 {len(df)} 个交易对")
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
        limit: int = 300
    ) -> pd.DataFrame:
        """
        获取K线数据

        Args:
            symbol: 交易对（如'BTC-USD'）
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
            granularity = interval_mapping.get(interval)
            if granularity is None:
                raise ValueError(f'unsupported_interval:{interval}')

            # 构建请求参数
            endpoint = self.config['api_endpoints']['candles'].format(product_id=symbol.upper())
            params = {
                'granularity': granularity
            }

            # Coinbase时间参数格式为ISO 8601
            if start_date:
                params['start'] = start_date.isoformat()
            if end_date:
                params['end'] = end_date.isoformat()

            # 发送请求
            response = self._request('GET', endpoint, params=params)

            if not response or not isinstance(response, list):
                self.last_error=f"coinbase_kdata_error:{type(response).__name__}"
                _df=pd.DataFrame(); _df.attrs['error']=self.last_error; return _df

            # 转换为DataFrame
            # Coinbase返回格式: [time, low, high, open, close, volume]
            df = pd.DataFrame(response, columns=[
                'timestamp', 'low', 'high', 'open', 'close', 'volume'
            ])

            # 数据类型转换
            df['datetime'] = pd.to_datetime(df['timestamp'], unit='s')
            numeric_cols = ['open', 'high', 'low', 'close', 'volume']

            for col in numeric_cols:
                df[col] = pd.to_numeric(df[col], errors='coerce')

            # 设置索引
            df = df.set_index('datetime')

            # 选择主要列（按标准顺序）
            df = df[['open', 'high', 'low', 'close', 'volume']]

            # Coinbase返回的数据可能是倒序的，需要排序
            df = df.sort_index()

            # 限制条数(非法limit已请求前拒绝;返回核行数<=有效limit)
            if len(df) > _effective_limit:
                df = df.tail(_effective_limit)

            from plugins.data_sources.crypto._kline_validation import validate_kline_df as _vk
            df = _vk(df, start_date, end_date, _effective_limit)
            if not df.empty:
                df.attrs['requested_limit'] = limit
                df.attrs['effective_limit'] = _effective_limit
                if limit > _effective_limit:
                    df.attrs['partial'] = True; df.attrs['degraded'] = True
                    df.attrs['truncated'] = True
            if df.empty:
                self.last_error = df.attrs.get('error','invalid_kline_rows'); return df
            self.logger.info(f"获取 {symbol} K线数据成功，共 {len(df)} 条记录")
            return df

        except Exception as e:
            self.logger.error(f"获取K线数据失败 {symbol}: {e}")
            return _empty_error_df(self)

    def get_24hr_stats(self, symbol: str) -> Dict[str, Any]:
        """
        获取24小时统计数据

        Args:
            symbol: 交易对

        Returns:
            Dict: 24小时统计数据
        """
        try:
            endpoint = self.config['api_endpoints']['stats'].format(product_id=symbol.upper())
            response = self._request('GET', endpoint)

            # 裸真值修复:error dict/无统计字段不得冒充24h统计
            if isinstance(response, dict) and response and not response.get('error'):
                from core.bool_parsing import strict_bool as _sb
                _bad = _sb(response.get('degraded')) or (
                    'success' in response and not _sb(response.get('success')))
                for _k in ('product_id', 'symbol'):
                    _sym = response.get(_k)
                    if _sym is not None and str(_sym).upper() != str(symbol).upper():
                        _bad = True
                import math as _m
                _has_stat = False
                for _k in ('last', 'open', 'high', 'low', 'volume', 'price'):
                    _v = response.get(_k)
                    if isinstance(_v, bool) or _v is None:
                        continue
                    try:
                        if _m.isfinite(float(_v)):
                            _has_stat = True
                            break
                    except (TypeError, ValueError):
                        continue
                if not _bad and _has_stat:
                    return __import__('copy').deepcopy(response)
                self.last_error = str(response.get('error') or 'invalid_24hr_stats')
                return {'error': self.last_error, 'degraded': True}

            self.last_error = str((response or {}).get('error') if isinstance(response, dict)
                                  else 'empty_response')
            return {'error': self.last_error, 'degraded': True}

        except Exception as e:
            self.logger.error(f"获取24小时统计数据失败 {symbol}: {e}")
            return {'error': str(e), 'degraded': True}

    def get_real_time_price(self, symbols: Optional[List[str]] = None) -> pd.DataFrame:
        """
        获取实时价格

        Args:
            symbols: 交易对列表（可选）

        Returns:
            pd.DataFrame: 实时价格数据
        """
        try:
            if not symbols:
                symbols = self.major_symbols
            if isinstance(symbols,(str,bytes)) or not isinstance(symbols,(list,tuple)):
                self.last_error='symbols须列表拒绝逐字拆分'; return _empty_error_df(self)
            prices_data = []; _failed=[]
            for symbol in symbols:
              try:
                if not isinstance(symbol,str) or not symbol.strip(): _failed.append(repr(symbol)); continue
                endpoint = self.config['api_endpoints']['ticker'].format(product_id=symbol.upper())
                response = self._request('GET', endpoint)
                if isinstance(response, dict) and 'price' in response:
                    if any(response.get(_k) is not None and str(response.get(_k)).upper() != symbol.upper()
                           for _k in ('product_id', 'symbol')):
                        _failed.append(symbol); continue
                    def _f(k):
                        v=response.get(k)
                        if v is None or isinstance(v, bool): return None
                        fv=float(v)
                        import math as _m
                        return fv if _m.isfinite(fv) and fv>=0 else None
                    _price=_f('price')
                    if _price is None or _price<=0: _failed.append(symbol); continue
                    _bid,_ask=_f('bid'),_f('ask')
                    if (_bid is not None and _bid<=0) or (_ask is not None and _ask<=0) or (_bid and _ask and _bid>=_ask):
                        _failed.append(symbol); continue
                    from plugins.data_sources.crypto._kline_validation import depth_alias_flags as _daf_cb
                    _fl,_ts_cb,_ts_conflict_cb=_daf_cb(response, ('time','timestamp','ts'))
                    prices_data.append({'symbol':symbol,'price':_price,'volume_24h':_f('volume'),'bid':_bid,'ask':_ask,'size':_f('size'),'timestamp':_ts_cb,'stale':_fl['stale'],'stale_unknown':_fl['stale_unknown'],'timestamp_status':_fl['timestamp_status'],'degraded':_fl['degraded']})
                else: _failed.append(symbol)
              except Exception as _e:
                _failed.append(symbol); self.logger.warning(f"Coinbase单标的失败隔离 {symbol}: {_e}")
            df = pd.DataFrame(prices_data)
            if _failed: df.attrs['degraded']=True; df.attrs['failed_symbols']=_failed; df.attrs['partial']=bool(prices_data)
            if prices_data and any(r.get('degraded') for r in prices_data):
                df.attrs['degraded']=True
                df.attrs['stale_symbols']=[r['symbol'] for r in prices_data if r.get('stale') or r.get('stale_unknown')]

            if not df.empty:
                self.logger.info(f"获取实时价格成功，共 {len(df)} 个交易对")

            return df

        except Exception as e:
            self.logger.error(f"获取实时价格失败: {e}")
            return _empty_error_df(self)

    def get_market_depth(self, symbol: str, level: int = 2) -> Dict[str, Any]:
        """
        获取市场深度

        Args:
            symbol: 交易对
            level: 深度级别（1: 仅最优价, 2: 前50档, 3: 完整订单簿）

        Returns:
            Dict: 市场深度数据
        """
        if isinstance(level, bool) or not isinstance(level, int) or level not in (1, 2, 3):
            self.last_error = 'invalid_level'
            return {'error': 'invalid_level', 'degraded': True}
        try:
            endpoint = self.config['api_endpoints']['book'].format(product_id=symbol.upper())
            params = {'level': level}

            response = self._request('GET', endpoint, params=params)

            if not response:
                self.last_error = getattr(self, 'last_error', None) or 'depth_unavailable'
                return {'error': self.last_error, 'degraded': True}

            if any(response.get(_k) is not None and str(response.get(_k)).upper() != str(symbol).upper()
                   for _k in ('product_id', 'symbol')):
                self.last_error = 'depth_identity_mismatch'
                return {'error': self.last_error, 'degraded': True}
            def _side_c(_rows):
                if not isinstance(_rows, list) or not _rows:
                    raise ValueError('empty_side')
                _out = []
                for _row in _rows:
                    if not isinstance(_row, (list, tuple)) or len(_row) < 2:
                        raise ValueError('bad_level')
                    if isinstance(_row[0], bool) or isinstance(_row[1], bool):
                        raise ValueError('bool_level')
                    _out.append([float(_row[0]), float(_row[1])])
                return _out
            try:
                _bids_c = _side_c(response.get('bids')); _asks_c = _side_c(response.get('asks'))
            except (ValueError, TypeError) as e:
                self.last_error = f'depth_invalid:{e}'
                return {'error': self.last_error, 'degraded': True}
            _bp = [x[0] for x in _bids_c]; _ap = [x[0] for x in _asks_c]
            if _bp != sorted(_bp, reverse=True) or _ap != sorted(_ap) or len(set(_bp)) != len(_bp) or len(set(_ap)) != len(_ap):
                self.last_error = 'depth_unordered'
                return {'error': self.last_error, 'degraded': True}
            from plugins.data_sources.crypto._kline_validation import (
                depth_alias_flags as _daf, valid_sequence_id as _vsi)
            _flags, _ts_c, _ts_conflict = _daf(
                response, ('time', 'timestamp', 'ts'))
            _seq_vals = [response[_k] for _k in
                         ('sequence', 'lastUpdateId', 'last_update_id')
                         if response.get(_k) is not None]
            _seqs = [_vsi(v) for v in _seq_vals]
            _seq_ok = bool(_seqs) and all(v is not None for v in _seqs) \
                and len(set(_seqs)) == 1
            depth_data = {
                'symbol': symbol, 'bids': _bids_c, 'asks': _asks_c,
                'sequence': _seqs[0] if _seq_ok else None,
                'sequence_status': 'ok' if _seq_ok else (
                    'missing' if not _seq_vals else 'invalid_or_conflict'),
                'timestamp': _ts_c, 'stale': _flags['stale'],
                'stale_unknown': _flags['stale_unknown'],
                'timestamp_status': _flags['timestamp_status'],
                'timestamp_age_seconds': _flags['timestamp_age_seconds'],
                'degraded': bool(_flags['degraded'] or not _seq_ok),
            }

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
            limit: 数量（Coinbase默认返回100条）

        Returns:
            pd.DataFrame: 成交数据
        """
        if not _valid_limit(limit):
            self.last_error = 'invalid_limit'
            return _empty_error_df(self, 'invalid_limit')
        try:
            endpoint = self.config['api_endpoints']['trades'].format(product_id=symbol.upper())
            response = self._request('GET', endpoint)

            if not response or not isinstance(response, list):
                return _empty_error_df(self)

            _rows=[r for r in response if isinstance(r,dict)
                   and (r.get('product_id') is not None or r.get('symbol') is not None)
                   and all(r.get(_k) is None or str(r.get(_k)).upper()==str(symbol).upper()
                           for _k in ('product_id','symbol'))]
            if len(_rows)!=len(response):
                self.last_error='product_id_mismatch'; return _empty_error_df(self)
            df = pd.DataFrame(_rows[:limit])  # 返回核行数<=limit
            if df.empty:
                return _empty_error_df(self)

            # 数据类型转换
            if 'time' in df.columns:
                df['datetime'] = pd.to_datetime(df['time'], errors='coerce', utc=True)
            if 'price' in df.columns:
                df['price'] = pd.to_numeric(df['price'], errors='coerce')
            if 'size' in df.columns:
                df['qty'] = pd.to_numeric(df['size'], errors='coerce')

            _bad=pd.Series(False,index=df.index)
            for _c in ('price','qty'):
                if _c in df.columns: _bad=_bad|~df[_c].map(lambda x: x==x and abs(x)!=float('inf') and x>0)
            if _bad.any():
                df=df[~_bad].copy(); df.attrs['partial']=True; df.attrs['dropped_bad_rows']=int(_bad.sum())
            if df.empty:
                return _empty_error_df(self)
            # 成交时间新鲜度与depth同口径:未来>5s/最新成交超龄60s/
            # 无戳不可解析标stale/degraded,不冒充新鲜recent trades
            from plugins.data_sources.crypto._kline_validation import (
                depth_timestamp_flags as _dtf_trades)
            if 'datetime' in df.columns and df['datetime'].notna().all():
                _flags = _dtf_trades(df['datetime'].max().to_pydatetime())
            else:
                _flags = _dtf_trades(None)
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
                    limit=kwargs.get('limit', 300)
                )

            elif data_type in ['realtime', 'real_time_quote']:
                symbols = kwargs.get('symbols', [symbol])
                return self.get_real_time_price(symbols)

            elif data_type == '24hr_stats':
                return self.get_24hr_stats(symbol)

            elif data_type in ['depth', 'market_depth']:
                return self.get_market_depth(symbol, kwargs.get('level', 2))

            elif data_type == 'trades':
                return self.get_recent_trades(symbol, kwargs.get('limit', 100))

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
def create_plugin() -> CoinbasePlugin:
    """创建插件实例"""
    return CoinbasePlugin()


# 插件元数据
PLUGIN_METADATA = {
    "name": "Coinbase加密货币数据源",
    "version": "2.0.0",
    "description": "提供Coinbase交易所数字货币实时和历史数据，生产级实现",
    "author": "FactorWeave-Quant 开发团队",
    "plugin_type": "data_source_crypto",
    "asset_types": ["crypto"],
    "data_types": ["historical_kline", "real_time_quote", "market_depth", "trade_tick"],
    "exchanges": ["coinbase"],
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
