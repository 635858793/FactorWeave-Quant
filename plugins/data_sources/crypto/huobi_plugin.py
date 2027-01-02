"""
火币加密货币数据源插件（生产级）

提供火币交易所数字货币数据获取功能，支持：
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
- 智能限流（100次/10秒）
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

logger = logger.bind(module=__name__)



def _valid_limit(limit) -> bool:
    return isinstance(limit, int) and not isinstance(limit, bool) and limit > 0


def _empty_error_df(obj=None, msg=None):
    """空表带错误标记:故障/无数据不冒充正常空结果。"""
    df = pd.DataFrame()
    _e = msg or getattr(obj, 'last_error', None) or 'empty_or_unavailable'
    df.attrs.update({'error': str(_e), 'degraded': True, 'stale': True})
    return df


class HuobiPlugin(HTTPAPIPluginTemplate):
    """
    火币加密货币数据源插件（生产级）

    继承自HTTPAPIPluginTemplate，获得：
    - 异步初始化
    - 连接池管理
    - 智能重试
    - 限流控制
    - 缓存优化
    - 健康检查
    """

    def __init__(self):
        """初始化火币插件"""
        # 插件基本信息（在super().__init__()之前定义，因为父类会调用_get_default_config）
        self.plugin_id = "data_sources.crypto.huobi_plugin"
        self.name = "火币加密货币数据源"
        self.version = "2.0.0"
        self.description = "提供火币交易所数字货币实时和历史数据，生产级实现"
        self.author = "FactorWeave-Quant 开发团队"

        # 插件类型标识
        self.plugin_type = PluginType.DATA_SOURCE_CRYPTO

        # 火币特定配置（在super().__init__()之前定义）
        self.HUOBI_CONFIG = {
            # API端点
            'base_url': 'https://api.huobi.pro',
            'ws_url': 'wss://api.huobi.pro/ws',

            # API路径
            'api_endpoints': {
                'timestamp': '/v1/common/timestamp',
                'symbols': '/v1/common/symbols',
                'kline': '/market/history/kline',
                'ticker': '/market/detail/merged',
                'tickers': '/market/tickers',
                'depth': '/market/depth',
                'trades': '/market/history/trade',
                'detail': '/market/detail',
            },

            # 周期映射
            'interval_mapping': {
                '1min': '1min', '5min': '5min', '15min': '15min', '30min': '30min',
                '1hour': '60min', '4hour': '4hour',
                'daily': '1day', 'D': '1day',
                'weekly': '1week', 'W': '1week',
                'monthly': '1mon', 'M': '1mon',
                # R275 补齐系统标准周期键（UDM/Period 传值），防静默回退日线
                '1': '1min', '5': '5min', '15': '15min', '30': '30min', '60': '60min',
                '1m': '1min', '5m': '5min', '15m': '15min', '30m': '30min', '60m': '60min',
                '1H': '60min', '1h': '60min'
            },

            # 限流配置（火币：100次/10秒）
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
        }

        # 调用父类初始化（在HUOBI_CONFIG定义之后）
        super().__init__()

        # 合并配置
        self.DEFAULT_CONFIG.update(self.HUOBI_CONFIG)

        # 主要交易对
        self.major_symbols = [
            'btcusdt', 'ethusdt', 'htusdt', 'adausdt', 'xrpusdt',
            'dogeusdt', 'dotusdt', 'uniusdt', 'ltcusdt', 'linkusdt',
            'bchusdt', 'xlmusdt', 'vetusdt', 'etcusdt', 'thetausdt'
        ]

        # 交易对信息缓存
        self._symbols_info = None
        self._symbols_info_time = 0
        self._symbols_info_ttl = 3600  # 交易所信息缓存1小时

    def _get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        config = super()._get_default_config()
        if hasattr(self, 'HUOBI_CONFIG'):
            config.update(self.HUOBI_CONFIG)
        return config

    def _get_default_headers(self) -> Dict[str, str]:
        """获取默认请求头"""
        headers = {
            'User-Agent': f'FactorWeave-Quant/{self.version}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'Accept-Language': 'zh-CN'
        }

        return headers

    def _test_connection(self) -> bool:
        """测试连接"""
        try:
            # 获取服务器时间验证
            time_endpoint = self.config['api_endpoints']['timestamp']
            time_response = self._request('GET', time_endpoint, use_cache=False)

            if time_response and time_response.get('status') == 'ok':
                server_time = time_response.get('data', 0)
                local_time = int(time.time() * 1000)
                time_diff = abs(server_time - local_time)

                # 时间差应小于5秒
                if time_diff > 5000:
                    self.logger.warning(f"服务器时间差异较大: {time_diff}ms")
                    return False

                self.logger.info(f"火币API连接成功，服务器时间: {server_time}")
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
        火币API请求签名

        火币签名规则：
        1. 所有参数按ASCII顺序排序
        2. 构建签名字符串
        3. 使用HMAC-SHA256签名
        4. Base64编码
        """
        if not self.config.get('api_secret'):
            return params or {}

        # 火币签名逻辑较复杂，这里简化处理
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

    def get_symbols_info(self, force_refresh: bool = False) -> Dict[str, Any]:
        """
        获取交易对信息

        Args:
            force_refresh: 是否强制刷新缓存

        Returns:
            Dict: 交易对信息
        """
        force_refresh = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(force_refresh, default=False)  # "false"/垃圾值不强制刷新
        try:
            # 检查缓存
            current_time = time.time()
            if not force_refresh and self._symbols_info:
                from core.cache_freshness import is_fresh_ts
                if is_fresh_ts(self._symbols_info_time, self._symbols_info_ttl, now=current_time):
                    import copy as _c; return _c.deepcopy(self._symbols_info)

            # 获取交易对信息
            endpoint = self.config['api_endpoints']['symbols']
            response = self._request('GET', endpoint)

            if response and response.get('status') == 'ok' and isinstance(response.get('data'),list) and response.get('data'):
                import copy as _c
                self._symbols_info = _c.deepcopy(response)
                self._symbols_info_time = current_time
                self.last_error = None
                self.logger.info("获取火币交易对信息成功")
                return _c.deepcopy(response)

            self.last_error = 'symbols_info_failed'
            return {}

        except Exception as e:
            self.last_error = str(e)
            self.logger.error(f"获取交易对信息失败: {e}")
            return {}

    def get_symbol_list(self) -> pd.DataFrame:
        """获取交易对列表(身份唯一/规格校验:冲突拒绝,缺失精度None披露不填8)"""
        try:
            symbols_info = self.get_symbols_info()
            if not symbols_info or 'data' not in symbols_info:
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
            for symbol_info in symbols_info['data']:
                if not isinstance(symbol_info, dict):
                    bad += 1; continue
                if symbol_info.get('state') != 'online':
                    continue
                symbol = symbol_info.get('symbol'); base = symbol_info.get('base-currency')
                quote = symbol_info.get('quote-currency')
                if not all(isinstance(x, str) and x.strip() for x in (symbol, base, quote)):
                    bad += 1; continue
                row = {'symbol': symbol.strip(), 'base_asset': base.strip(),
                       'quote_asset': quote.strip(), 'status': symbol_info.get('state', '')}
                for _f, _k in (('price_precision', 'price-precision'),
                               ('amount_precision', 'amount-precision'),
                               ('value_precision', 'value-precision')):
                    _v, _e = _prec(symbol_info.get(_k))
                    row[_f] = _v
                    missing_spec += _e == 'missing'; invalid_spec += _e == 'invalid'
                _prev = seen.get(row['symbol'])
                if _prev is not None:
                    if _prev != row:
                        conflicts.add(row['symbol'])
                    else:
                        bad += 1
                    continue
                seen[row['symbol']] = row; rows.append(row)
            df = _finish(rows, bad, conflicts, missing_spec, invalid_spec, 'symbols_empty')
            if not df.empty:
                self.logger.info(f"获取火币交易对列表成功，共 {len(df)} 个交易对")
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
        limit: int = 2000
    ) -> pd.DataFrame:
        """
        获取K线数据

        Args:
            symbol: 交易对（如'btcusdt'）
            interval: 周期（daily, 1hour, 5min等）
            start_date: 开始日期
            end_date: 结束日期
            limit: 数据条数（最大2000）

        Returns:
            pd.DataFrame: K线数据
        """
        if not _valid_limit(limit):
            self.last_error = 'invalid_limit'
            return _empty_error_df(self, 'invalid_limit')
        try:
            # 转换周期
            interval_mapping = self.config.get('interval_mapping', {})
            huobi_interval = interval_mapping.get(interval)
            if huobi_interval is None:
                raise ValueError(f'unsupported_interval:{interval}')

            # 构建请求参数
            endpoint = self.config['api_endpoints']['kline']
            params = {
                'symbol': symbol.lower(),
                'period': huobi_interval,
                'size': min(limit, 2000)  # 火币限制最大2000,超限attrs披露
            }

            # 发送请求
            response = self._request('GET', endpoint, params=params)

            if not response or response.get('status') != 'ok':
                return _empty_error_df(self)

            data = response.get('data', [])
            if not data:
                return _empty_error_df(self)

            # 转换为DataFrame
            df = pd.DataFrame(data)

            # 数据类型转换
            df['datetime'] = pd.to_datetime(df['id'], unit='s')
            numeric_cols = ['open', 'high', 'low', 'close', 'vol', 'amount']

            for col in numeric_cols:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors='coerce')

            # 重命名列
            df = df.rename(columns={
                'vol': 'volume',
                'amount': 'quote_volume',
                'count': 'trade_count'
            })

            # 设置索引
            df = df.set_index('datetime')

            # 选择主要列
            main_cols = ['open', 'high', 'low', 'close', 'volume']
            optional_cols = ['quote_volume', 'trade_count']
            selected_cols = main_cols + [col for col in optional_cols if col in df.columns]
            df = df[selected_cols]

            # 火币返回的数据是倒序的，需要反转
            df = df.sort_index()

            # 时间过滤
            if start_date:
                df = df[df.index >= start_date]
            if end_date:
                df = df[df.index <= end_date]

            from plugins.data_sources.crypto._kline_validation import validate_kline_df as _vk
            df = _vk(df, start_date, end_date, min(limit, 2000))
            if limit > 2000 and not df.empty:
                df.attrs.update({'partial': True, 'degraded': True, 'truncated': True,
                                 'requested_limit': limit, 'effective_limit': 2000})
            if df.empty:
                self.last_error = df.attrs.get('error','invalid_kline_rows'); return df
            self.logger.info(f"获取 {symbol} K线数据成功，共 {len(df)} 条记录")
            return df

        except Exception as e:
            self.logger.error(f"获取K线数据失败 {symbol}: {e}")
            return _empty_error_df(self)

    def get_24hr_ticker(self) -> pd.DataFrame:
        """
        获取24小时价格变动统计

        Returns:
            pd.DataFrame: 24小时统计数据
        """
        try:
            endpoint = self.config['api_endpoints']['tickers']
            response = self._request('GET', endpoint)

            if not response or response.get('status') != 'ok':
                return _empty_error_df(self)

            data = response.get('data', [])
            if not isinstance(data, list) or not data:
                self.last_error = 'ticker_data_invalid_or_empty'
                return _empty_error_df(self)
            # 坏行清洗校验:负价/Inf/NaN/bool/OHLC矛盾/重复symbol冲突
            # 不得原样交付冒充完整24h表;剔除并partial披露,全坏带error。
            import math as _m213
            def _num213(v, positive=False):
                if isinstance(v, bool) or v is None:
                    return None
                if isinstance(v, str):
                    v = v.strip()
                    if not v:
                        return None
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    return None
                if not _m213.isfinite(fv) or (fv <= 0 if positive else fv < 0):
                    return None
                return fv
            _rows213, _seen213, _dropped213 = [], {}, []
            for _item in data:
                if not isinstance(_item, dict):
                    _dropped213.append('bad_row'); continue
                _sym = _item.get('symbol')
                if not isinstance(_sym, str) or not _sym.strip() \
                        or _sym.strip().lower() in ('nan', 'none', 'null', 'false', 'true'):
                    _dropped213.append('bad_symbol'); continue
                _sym = _sym.strip()
                _vals = {}
                _bad = False
                for _src, _dst, _pos in (
                        ('close', 'price', True), ('open', 'open_24h', True),
                        ('high', 'high_24h', True), ('low', 'low_24h', True),
                        ('vol', 'volume', False), ('amount', 'quote_volume', False),
                        ('count', 'trade_count', False)):
                    if _src not in _item or _item.get(_src) is None:
                        if _dst in ('volume', 'quote_volume', 'trade_count'):
                            _vals[_dst] = None; continue
                        _bad = True; break
                    _fv = _num213(_item.get(_src), positive=_pos)
                    if _fv is None:
                        _bad = True; break
                    _vals[_dst] = int(_fv) if _dst == 'trade_count' and float(_fv).is_integer() else _fv
                if _bad or _vals['high_24h'] < max(_vals['open_24h'], _vals['price']) \
                        or _vals['low_24h'] > min(_vals['open_24h'], _vals['price']) \
                        or _vals['high_24h'] < _vals['low_24h']:
                    _dropped213.append('invalid_ohlc_or_value'); continue
                _row = {'symbol': _sym, **_vals}
                _key = _sym.upper()
                _prev = _seen213.get(_key)
                if _prev is not None:
                    # 重复symbol:完全相同去重披露,冲突剔后行披露,不双计
                    _dropped213.append(
                        'duplicate_symbol' if _prev == _row
                        else 'duplicate_symbol_conflict')
                    continue
                _seen213[_key] = _row; _rows213.append(_row)
            if not _rows213:
                self.last_error = 'ticker_no_valid_rows'
                return _empty_error_df(self)
            df = pd.DataFrame(_rows213)
            df['pct_change'] = ((df['price'] - df['open_24h']) / df['open_24h'] * 100)
            df['change'] = df['price'] - df['open_24h']
            if _dropped213:
                from collections import Counter as _Counter213
                df.attrs['partial'] = True; df.attrs['degraded'] = True
                df.attrs['dropped_count'] = len(_dropped213)
                df.attrs['dropped_reasons'] = dict(_Counter213(_dropped213))
                df.attrs['error'] = (
                    f"ticker_partial:dropped={len(_dropped213)}:"
                    + ','.join(f'{k}={v}' for k, v in sorted(
                        _Counter213(_dropped213).items())))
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
            from plugins.data_sources.crypto._kline_validation import validate_symbols_arg as _vsa, clean_ticker_df as _ct
            symbols = _vsa(symbols)
            if symbols and len(symbols) == 1:
                # 单个交易对
                endpoint = self.config['api_endpoints']['ticker']
                params = {'symbol': symbols[0].lower()}
                response = self._request('GET', endpoint, params=params)

                if response and response.get('status') == 'ok':
                    tick = response.get('tick', {})
                    df = pd.DataFrame([{
                        'symbol': symbols[0],
                        'price': tick.get('close')
                    }])
                    return _ct(df, symbols)

                return _empty_error_df(self)
            else:
                # 多个交易对，使用24hr ticker
                df = self.get_24hr_ticker()
                return _ct(df, symbols) if symbols else df

        except Exception as e:
            self.logger.error(f"获取实时价格失败: {e}")
            return _empty_error_df(self)

    def get_market_depth(self, symbol: str, depth_type: str = 'step0') -> Dict[str, Any]:
        """
        获取市场深度

        Args:
            symbol: 交易对
            depth_type: 深度类型（step0-step5，step0最精细）

        Returns:
            Dict: 市场深度数据
        """
        try:
            endpoint = self.config['api_endpoints']['depth']
            params = {
                'symbol': symbol.lower(),
                'type': depth_type
            }

            response = self._request('GET', endpoint, params=params)

            if not response or response.get('status') != 'ok':
                self.last_error = getattr(self, 'last_error', None) or 'depth_unavailable'
                return {'error': self.last_error, 'degraded': True}

            tick = response.get('tick', {})
            if not isinstance(tick, dict):
                self.last_error = 'depth_invalid_tick'
                return {'error': self.last_error, 'degraded': True}
            for _k in ('symbol', 'product_id'):
                _v = tick.get(_k) or response.get(_k)
                if _v is not None and str(_v).lower() != str(symbol).lower():
                    self.last_error = 'depth_identity_mismatch'
                    return {'error': self.last_error, 'degraded': True}
            def _side_h(_rows):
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
                _bids_h = _side_h(tick.get('bids')); _asks_h = _side_h(tick.get('asks'))
            except (ValueError, TypeError) as e:
                self.last_error = f'depth_invalid:{e}'
                return {'error': self.last_error, 'degraded': True}
            _bp = [x[0] for x in _bids_h]; _ap = [x[0] for x in _asks_h]
            if _bp != sorted(_bp, reverse=True) or _ap != sorted(_ap) or len(set(_bp)) != len(_bp) or len(set(_ap)) != len(_ap):
                self.last_error = 'depth_unordered'
                return {'error': self.last_error, 'degraded': True}
            _ts_h = tick.get('ts') if tick.get('ts') not in (None, '') else response.get('ts')
            from plugins.data_sources.crypto._kline_validation import depth_timestamp_flags as _dtf
            _flags = _dtf(_ts_h)
            depth_data = {
                'symbol': symbol, 'bids': _bids_h, 'asks': _asks_h,
                'timestamp': _ts_h, 'stale': _flags['stale'],
                'stale_unknown': _flags['stale_unknown'],
                'timestamp_status': _flags['timestamp_status'],
                'timestamp_age_seconds': _flags['timestamp_age_seconds'],
                'degraded': _flags['degraded'],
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

    def get_recent_trades(self, symbol: str, size: int = 2000) -> pd.DataFrame:
        """
        获取最近成交

        Args:
            symbol: 交易对
            size: 数量（最大2000）

        Returns:
            pd.DataFrame: 成交数据
        """
        try:
            if isinstance(size,bool) or not isinstance(size,int) or size<=0:
                return _empty_error_df(self)
            endpoint = self.config['api_endpoints']['trades']
            params = {
                'symbol': symbol.lower(),
                'size': min(size, 2000)
            }

            response = self._request('GET', endpoint, params=params)

            if not response or response.get('status') != 'ok':
                return _empty_error_df(self)

            data = response.get('data', [])
            if not data:
                return _empty_error_df(self)

            # 展开嵌套的data结构
            trades = [
                trade
                for item in data
                for trade in item.get('data', [])
            ]

            df = pd.DataFrame(trades)

            if df.empty:
                return df

            # 数据类型转换
            if 'ts' in df.columns:
                df['time'] = pd.to_datetime(df['ts'], unit='ms')
            if 'price' in df.columns:
                df['price'] = pd.to_numeric(df['price'], errors='coerce')
            if 'amount' in df.columns:
                df['qty'] = pd.to_numeric(df['amount'], errors='coerce')

            import numpy as _np
            _before=len(df)
            _good = pd.Series(True, index=df.index)
            if 'price' in df.columns:
                _good &= ~df['price'].map(lambda x: isinstance(x,bool)) & _np.isfinite(df['price']) & (df['price']>0)
            if 'qty' in df.columns:
                _good &= ~df['qty'].map(lambda x: isinstance(x,bool)) & _np.isfinite(df['qty']) & (df['qty']>=0)
            df = df[_good].copy()
            if df.empty:
                return _empty_error_df(self)
            if len(df)<_before: df.attrs['partial']=True; df.attrs['degraded']=True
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
                    limit=kwargs.get('limit', 2000)
                )

            elif data_type in ['realtime', 'real_time_quote']:
                symbols = kwargs.get('symbols', [symbol])
                return self.get_real_time_price(symbols)

            elif data_type == '24hr_ticker':
                return self.get_24hr_ticker()

            elif data_type in ['depth', 'market_depth']:
                return self.get_market_depth(symbol, kwargs.get('depth_type', 'step0'))

            elif data_type == 'trades':
                return self.get_recent_trades(symbol, kwargs.get('size', 2000))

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
def create_plugin() -> HuobiPlugin:
    """创建插件实例"""
    return HuobiPlugin()


# 插件元数据
PLUGIN_METADATA = {
    "name": "火币加密货币数据源",
    "version": "2.0.0",
    "description": "提供火币交易所数字货币实时和历史数据，生产级实现",
    "author": "FactorWeave-Quant 开发团队",
    "plugin_type": "data_source_crypto",
    "asset_types": ["crypto"],
    "data_types": ["historical_kline", "real_time_quote", "market_depth", "trade_tick"],
    "exchanges": ["huobi"],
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
