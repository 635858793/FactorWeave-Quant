"""
文华财经期货数据源插件（生产级）

提供文华财经期货数据获取功能，支持：
- 国内期货主力合约数据
- 历史K线数据（多周期）
- 实时行情数据
- 持仓数据
- 成交数据

技术特性：
- 异步初始化（快速启动）
- HTTP连接池（高并发）
- 智能限流（1200次/分钟）
- 自动重试（指数退避）
- LRU缓存（提升性能）
- 健康检查（自动熔断）

注意: 文华财经需要专业版账号或API授权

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
from core.plugin_types import PluginType, AssetType, DataType
from core.cache_freshness import is_fresh_ts

logger = logger.bind(module=__name__)



def _empty_error_df(obj=None, msg=None):
    """空表带错误标记:故障/无数据不冒充正常空结果。"""
    df = pd.DataFrame()
    _e = msg or getattr(obj, 'last_error', None) or 'empty_or_unavailable'
    df.attrs.update({'error': str(_e), 'degraded': True, 'stale': True})
    return df


class WenhuaPlugin(HTTPAPIPluginTemplate):
    """
    文华财经期货数据源插件（生产级）

    继承自HTTPAPIPluginTemplate，获得：
    - 异步初始化
    - 连接池管理
    - 智能重试
    - 限流控制
    - 缓存优化
    - 健康检查
    """

    def __init__(self):
        """初始化文华财经插件"""
        # 插件基本信息（在super().__init__()之前定义，因为父类会调用_get_default_config）
        self.plugin_id = "data_sources.futures.wenhua_plugin"
        self.name = "文华财经期货数据源"
        self.version = "2.0.0"
        self.description = "文华财经期货数据源（端点未验证，未接入真实源，勿当生产可用）"
        self.author = "FactorWeave-Quant 开发团队"

        # 插件类型标识
        self.plugin_type = PluginType.DATA_SOURCE_FUTURES

        # 文华财经特定配置（在super().__init__()之前定义）
        self.WENHUA_CONFIG = {
            # API端点
            'base_url': 'http://www.wenhua.com.cn/data',
            'ws_url': 'ws://www.wenhua.com.cn/ws',

            # API路径
            'api_endpoints': {
                'ping': '/ping',
                'time': '/time',
                'instruments': '/instruments',
                'kline': '/kline',
                'tick': '/tick',
                'quotes': '/quotes',
                'depth': '/depth',
                'trades': '/trades',
                'positions': '/positions',
            },

            # 周期映射
            'interval_mapping': {
                '1min': '1', '3min': '3', '5min': '5', '15min': '15', '30min': '30',
                '1hour': '60', '2hour': '120', '4hour': '240',
                'daily': 'D', 'D': 'D',
                'weekly': 'W', 'W': 'W',
                'monthly': 'M', 'M': 'M',
                # R275 补齐系统标准周期键（UDM/Period 传值），防静默回退日线
                '1': '1', '5': '5', '15': '15', '30': '30', '60': '60',
                '1m': '1', '5m': '5', '15m': '15', '30m': '30', '60m': '60',
                '1H': '60', '1h': '60'
            },

            # 期货品种分类
            'commodity_categories': {
                'metal': ['CU', 'AL', 'ZN', 'PB', 'NI', 'SN', 'AU', 'AG'],  # 金属
                'energy': ['FU', 'SC', 'LU', 'BU'],  # 能源化工
                'agriculture': ['C', 'CS', 'A', 'B', 'M', 'Y', 'P', 'OI', 'RM', 'CF', 'SR', 'TA'],  # 农产品
                'financial': ['IF', 'IH', 'IC', 'T', 'TF', 'TS'],  # 金融
            },

            # 交易所映射
            'exchange_mapping': {
                'SHFE': '上期所',  # 上海期货交易所
                'DCE': '大商所',   # 大连商品交易所
                'CZCE': '郑商所',  # 郑州商品交易所
                'CFFEX': '中金所',  # 中国金融期货交易所
                'INE': '上能源',   # 上海国际能源交易中心
            },

            # 限流配置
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

            # API认证（文华财经需要账号认证）
            'username': '',
            'password': '',
            'api_key': '',
            'api_secret': '',
        }

        # 调用父类初始化（在WENHUA_CONFIG定义之后）
        super().__init__()

        # 合并配置
        self.DEFAULT_CONFIG.update(self.WENHUA_CONFIG)

        # 主要合约
        self.major_symbols = [
            'CU2506', 'AL2506', 'ZN2506', 'RB2506', 'I2506',  # 金属
            'FU2506', 'SC2506', 'MA2506', 'TA2506',  # 能源化工
            'C2506', 'M2506', 'Y2506', 'P2506',  # 农产品
            'IF2501', 'IH2501', 'IC2501', 'T2503'  # 金融
        ]

        # 合约信息缓存
        self._instruments_info = None
        self._instruments_info_time = 0
        self._instruments_info_ttl = 3600  # 合约信息缓存1小时

    def _get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        config = super()._get_default_config()
        if hasattr(self, 'WENHUA_CONFIG'):
            config.update(self.WENHUA_CONFIG)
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
            headers['X-API-KEY'] = api_key

        return headers

    def _test_connection(self) -> bool:
        """测试连接"""
        try:
            # Ping测试
            ping_endpoint = self.config['api_endpoints']['ping']
            ping_response = self._request('GET', ping_endpoint, use_cache=False)

            _bad = ping_response is None or (isinstance(ping_response, dict) and bool(
                ping_response.get('error')
                or ping_response.get('success') is False
                or (isinstance(ping_response.get('success'), str)
                    and ping_response['success'].strip().lower() in ('false','0','no'))
                or (ping_response.get('code') is not None
                    and str(ping_response.get('code')) not in ('0','200','00000'))))
            if _bad:
                self.logger.warning("文华财经API Ping失败，服务器不可达或业务错误")
                # R248: 原实现"ping失败也返回True"导致连接验证形同虚设，
                # 与 R247 验证标准不一致（服务器不可达应判连接失败）
                return False

            self.logger.info(f"文华财经API连接成功")
            return True

        except Exception as e:
            self.logger.error(f"测试连接失败: {e}")
            # R248: 原实现异常时也返回True，改为失败（服务器不可达不应误判已连接）
            return False

    def _sign_request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict] = None,
        data: Optional[Dict] = None
    ) -> Dict:
        """
        文华财经API请求签名

        文华财经签名规则：
        1. 添加timestamp
        2. 构建签名字符串
        3. 使用HMAC-SHA256签名
        """
        if not self.config.get('api_secret'):
            return params or {}

        # 文华财经签名逻辑（简化处理）
        # 实际使用时需要根据文华财经的具体要求实现
        return params or {}

    def get_supported_asset_types(self) -> List[AssetType]:
        """获取支持的资产类型"""
        return [AssetType.FUTURES]

    def get_supported_data_types(self) -> List[DataType]:
        """获取支持的数据类型"""
        return [
            DataType.HISTORICAL_KLINE,
            DataType.REAL_TIME_QUOTE,
            DataType.MARKET_DEPTH,
            DataType.TRADE_TICK
        ]

    def get_instruments_info(self, force_refresh: bool = False) -> Dict[str, Any]:
        """
        获取合约信息

        Args:
            force_refresh: 是否强制刷新缓存

        Returns:
            Dict: 合约信息
        """
        try:
            # 检查缓存
            current_time = time.time()
            if not force_refresh and self._instruments_info:
                if is_fresh_ts(self._instruments_info_time, self._instruments_info_ttl, now=current_time):
                    return __import__('copy').deepcopy(self._instruments_info)

            # 获取合约信息
            endpoint = self.config['api_endpoints']['instruments']
            response = self._request('GET', endpoint)

            if response:
                self._instruments_info = response
                self._instruments_info_time = current_time
                self.logger.info("获取文华财经合约信息成功")
                return __import__('copy').deepcopy(response)  # 首返与缓存隔离

            # 如果API调用失败，返回空合约列表（不返回硬编码mock数据以避免品种参数错误）
            self.logger.warning("无法从文华财经API获取合约信息，返回空合约列表")
            return self._get_mock_instruments_info()

        except Exception as e:
            self.logger.error(f"获取合约信息失败: {e}")
            return self._get_mock_instruments_info()

    def _get_mock_instruments_info(self) -> Dict[str, Any]:
        """获取模拟合约信息（用于测试或API不可用时）
        
        注意：因不同品种的乘数、最小变动价位、保证金率差异巨大，
        硬编码mock数据会产生错误数据，此处返回空列表。
        请确保API可用以获取准确的合约信息。
        """
        self.logger.warning("合约信息API不可用，不返回硬编码mock数据，以避免各品种乘数/保证金率等参数错误")
        return {'data': []}

    def get_symbol_list(self) -> pd.DataFrame:
        """
        获取合约列表

        Returns:
            pd.DataFrame: 合约列表
        """
        try:
            instruments_info = self.get_instruments_info()

            if not instruments_info or 'data' not in instruments_info:
                return _empty_error_df(self)

            symbols_data = []

            for inst in instruments_info['data']:
                symbols_data.append({
                    'symbol': inst.get('symbol', ''),
                    'commodity': inst.get('commodity', ''),
                    'contract': inst.get('contract', ''),
                    'exchange': inst.get('exchange', ''),
                    'exchange_name': inst.get('exchange_name', ''),
                    'name': inst.get('name', ''),
                    'multiplier': inst.get('multiplier', 10),
                    'price_tick': inst.get('price_tick', 1),
                    'margin_rate': inst.get('margin_rate', 0.1),
                    'status': inst.get('status', 'trading'),
                })

            df = pd.DataFrame(symbols_data)
            self.logger.info(f"获取文华财经合约列表成功，共 {len(df)} 个合约")
            return df

        except Exception as e:
            self.logger.error(f"获取合约列表失败: {e}")
            return _empty_error_df(self)

    def get_kdata(
        self,
        symbol: str,
        interval: str = 'daily',
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        limit: int = 1000
    ) -> pd.DataFrame:
        """
        获取K线数据

        Args:
            symbol: 合约代码（如'CU2506'）
            interval: 周期（daily, 1hour, 5min等）
            start_date: 开始日期
            end_date: 结束日期
            limit: 数据条数

        Returns:
            pd.DataFrame: K线数据
        """
        try:
            # iter178: limit先验,非法不透传
            if isinstance(limit,bool) or not isinstance(limit,int) or limit<=0 or limit>100000:
                return _empty_error_df(self)
            if not isinstance(symbol,str) or not symbol.strip():
                return _empty_error_df(self)
            # 转换周期
            interval_mapping = self.config.get('interval_mapping', {})
            wenhua_interval = interval_mapping.get(interval)
            if wenhua_interval is None:
                raise ValueError(f'unsupported_interval:{interval}')

            # 构建请求参数
            endpoint = self.config['api_endpoints']['kline']
            params = {
                'symbol': symbol.upper(),
                'period': wenhua_interval,
                'limit': limit
            }

            # 添加时间范围
            if start_date:
                params['start'] = start_date.strftime('%Y%m%d')
            if end_date:
                params['end'] = end_date.strftime('%Y%m%d')

            # 发送请求
            response = self._request('GET', endpoint, params=params)

            if not response or 'data' not in response:
                self.logger.warning(f"无法从文华财经API获取K线数据 {symbol}，返回空数据")
                return _empty_error_df(self)

            data = response.get('data', [])
            if not data:
                return _empty_error_df(self)

            # 转换为DataFrame
            df = pd.DataFrame(data)

            # 数据类型转换
            if 'datetime' in df.columns:
                df['datetime'] = pd.to_datetime(df['datetime'])
            elif 'date' in df.columns:
                df['datetime'] = pd.to_datetime(df['date'])
            else:
                self.logger.warning(f"文华K线无时间字段拒绝编造日期 {symbol}")
                return _empty_error_df(self)
            if not {'open','high','low','close'}.issubset(df.columns):
                self.logger.warning(f"文华K线缺主列拒绝残缺成功 {symbol}: {list(df.columns)}")
                return _empty_error_df(self)

            numeric_cols = ['open', 'high', 'low', 'close', 'volume', 'amount', 'open_interest']

            for col in numeric_cols:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors='coerce')

            # iter178: 身份互核+整批校验,错票/未来/NaN/OHLC不一致拒绝假成功
            for _idc in ('symbol','code','contract'):
                if _idc in df.columns:
                    _vals={str(x).strip().upper() for x in df[_idc].dropna().unique()}
                    if _vals and _vals != {symbol.strip().upper()}:
                        self.logger.warning(f"文华K线身份冲突拒绝 {symbol}: {_vals}")
                        return _empty_error_df(self)
            if 'volume' not in df.columns:
                self.logger.warning(f"文华K线缺volume拒绝残缺成功 {symbol}")
                return _empty_error_df(self)
            for _c in ('open','high','low','close','volume'):
                if df[_c].map(lambda x: isinstance(x,bool)).any():
                    return _empty_error_df(self)
            # 设置索引
            df = df.set_index('datetime')
            try:
                from plugins.data_sources.crypto._kline_validation import validate_kline_df as _vk
            except Exception:
                _vk=None
            if _vk is not None:
                _checked=_vk(df[['open','high','low','close','volume']].copy(), limit=limit)
                if _checked.empty or _checked.attrs.get('error'):
                    self.logger.warning(f"文华K线整批校验拒绝 {symbol}: {_checked.attrs.get('error')}")
                    return _empty_error_df(self)
                df=df.loc[_checked.index]

            # 选择主要列
            main_cols = ['open', 'high', 'low', 'close', 'volume']
            optional_cols = ['amount', 'open_interest']
            selected_cols = main_cols + [col for col in optional_cols if col in df.columns]
            df = df[[col for col in selected_cols if col in df.columns]]

            self.logger.info(f"获取 {symbol} K线数据成功，共 {len(df)} 条记录")
            return df

        except Exception as e:
            self.logger.error(f"获取K线数据失败 {symbol}: {e}")
            return _empty_error_df(self)

    def get_real_time_quotes(self, symbols: Optional[List[str]] = None) -> pd.DataFrame:
        """
        获取实时行情

        Args:
            symbols: 合约列表（可选）

        Returns:
            pd.DataFrame: 实时行情数据
        """
        try:
            if isinstance(symbols,(str,bytes)) or (symbols is not None and (not isinstance(symbols,(list,tuple)) or any(not isinstance(x,str) or not x.strip() for x in symbols))):
                return _empty_error_df(self)
            if not symbols:
                symbols = self.major_symbols

            endpoint = self.config['api_endpoints']['quotes']
            params = {'symbols': ','.join(symbols)}

            response = self._request('GET', endpoint, params=params)

            if not response or 'data' not in response:
                self.logger.warning("无法从文华财经API获取实时行情，返回空数据")
                return _empty_error_df(self)

            data = response.get('data', [])
            if not data:
                return _empty_error_df(self)

            df = pd.DataFrame(data)

            if df.empty:
                return df

            # 数据类型转换
            numeric_cols = ['last_price', 'open', 'high', 'low', 'volume', 'amount',
                            'bid_price', 'ask_price', 'open_interest', 'pre_close']

            for col in numeric_cols:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors='coerce')

            # 剔除非有限价格行,不保留NaN冒充实时
            if 'last_price' in df.columns:
                import numpy as _np
                _before = len(df)
                df = df[_np.isfinite(df['last_price']) & (df['last_price'] > 0)].copy()
                df.attrs['dropped_nonfinite'] = _before - len(df)
                if df.empty:
                    return df
            # 计算涨跌幅:pre_close非正置NaN不产生inf
            if 'last_price' in df.columns and 'pre_close' in df.columns:
                import numpy as _np
                _pc = df['pre_close'].where(_np.isfinite(df['pre_close']) & (df['pre_close'] > 0))
                df['pct_change'] = ((df['last_price'] - _pc) / _pc * 100)
                df['change'] = df['last_price'] - _pc

            if 'symbol' not in df.columns:
                return _empty_error_df(self)
            _want={str(x).strip().upper() for x in symbols}
            _before=len(df)
            df=df[df['symbol'].astype(str).str.strip().str.upper().isin(_want)].copy()
            if df.empty:
                return _empty_error_df(self)
            _missing=sorted(_want-{str(x).strip().upper() for x in df['symbol']})
            if len(df)<_before or _missing:
                df.attrs['partial']=True; df.attrs['degraded']=True; df.attrs['missing_symbols']=_missing
            self.logger.info(f"获取实时行情成功，共 {len(df)} 个合约")
            return df

        except Exception as e:
            self.logger.error(f"获取实时行情失败: {e}")
            return _empty_error_df(self)

    def get_market_depth(self, symbol: str, level: int = 5) -> Dict[str, Any]:
        """
        获取市场深度

        Args:
            symbol: 合约代码
            level: 深度档位（1-5）

        Returns:
            Dict: 市场深度数据
        """
        try:
            if isinstance(level,bool) or not isinstance(level,int) or not (1<=level<=5):
                self.last_error='invalid_level'; return {'error': self.last_error, 'degraded': True}
            endpoint = self.config['api_endpoints']['depth']
            params = {
                'symbol': symbol.upper(),
                'level': level
            }

            response = self._request('GET', endpoint, params=params)

            if not response or 'data' not in response:
                self.last_error = getattr(self, 'last_error', None) or 'depth_unavailable'
                return {'error': self.last_error, 'degraded': True}

            data = response.get('data', {})
            if not isinstance(data, dict) or not data.get('bids') or not data.get('asks'):
                self.logger.warning(f"{symbol} 深度盘口为空/缺失,不构造空盘口成功")
                self.last_error = getattr(self, 'last_error', None) or 'depth_unavailable'
                return {'error': self.last_error, 'degraded': True}
            _ts = data.get('timestamp')
            if _ts is None:
                self.logger.warning(f"{symbol} 深度缺源时间戳,不盖now冒充新鲜")
                self.last_error = getattr(self, 'last_error', None) or 'depth_unavailable'
                return {'error': self.last_error, 'degraded': True}
            def _levels(rows):
                out=[]
                for price, volume in rows:
                    if isinstance(price,bool) or isinstance(volume,bool):
                        raise ValueError('bool level')
                    fp=float(price); fv=float(volume)
                    if fp!=fp or abs(fp)==float('inf') or fp<=0 or fv!=fv or abs(fv)==float('inf') or fv<0:
                        raise ValueError('nonfinite level')
                    out.append([fp, int(fv)])
                return out
            _rsym = data.get('symbol')
            if _rsym is not None and str(_rsym).strip().upper() != str(symbol).strip().upper():
                self.last_error='depth_symbol_mismatch'; return {'error': self.last_error, 'degraded': True}
            import pandas as _pd
            _ts_parsed = (_pd.to_datetime(_ts, unit='ms', errors='coerce', utc=True)
                          if isinstance(_ts,(int,float)) and not isinstance(_ts,bool) and abs(_ts)>1e11
                          else _pd.to_datetime(_ts, errors='coerce', utc=True))
            if pd.isna(_ts_parsed) or _ts_parsed > _pd.Timestamp.now(tz='UTC') + _pd.Timedelta(hours=1):
                self.last_error='depth_timestamp_invalid_or_future'; return {'error': self.last_error, 'degraded': True}
            depth_data = {
                'symbol': symbol,
                'bids': _levels(data.get('bids', [])),
                'asks': _levels(data.get('asks', [])),
                'timestamp': _ts,
                'received_at': int(time.time() * 1000),
            }
            if depth_data['bids'] and depth_data['asks'] and depth_data['bids'][0][0] >= depth_data['asks'][0][0]:
                self.last_error='crossed_book'; return {'error': self.last_error, 'degraded': True}
            self.logger.info(f"获取 {symbol} 市场深度成功")
            return depth_data

        except Exception as e:
            self.logger.error(f"获取市场深度失败 {symbol}: {e}")
            self.last_error = getattr(self, 'last_error', None) or 'depth_unavailable'
            return {'error': self.last_error, 'degraded': True}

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
            symbol: 合约代码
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
                    limit=kwargs.get('limit', 1000)
                )

            elif data_type in ['realtime', 'real_time_quote']:
                symbols = kwargs.get('symbols', [symbol])
                return self.get_real_time_quotes(symbols)

            elif data_type in ['depth', 'market_depth']:
                return self.get_market_depth(symbol, kwargs.get('level', 5))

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
def create_plugin() -> WenhuaPlugin:
    """创建插件实例"""
    return WenhuaPlugin()


# 插件元数据
PLUGIN_METADATA = {
    "name": "文华财经期货数据源",
    "version": "2.0.0",
    "description": "文华财经期货数据源（未接入：端点未验证，无授权真源）",
    "author": "FactorWeave-Quant 开发团队",
    "plugin_type": "data_source_futures",
    "asset_types": ["futures"],
    "data_types": ["historical_kline", "real_time_quote", "market_depth", "trade_tick"],
    "exchanges": ["SHFE", "DCE", "CZCE", "CFFEX", "INE"],
    "production_ready": False,
    "features": [
        "async_initialization",
        "connection_pool",
        "rate_limiting",
        "intelligent_retry",
        "lru_cache",
        "health_check",
        "circuit_breaker"
    ],
    "notes": "需要文华财经专业版账号或API授权才能访问完整功能"
}
