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

    @staticmethod
    def _ping_ok(response) -> bool:
        """探活正向证据 fail-closed:{} / success=0/'failed'/'error'
        等无正向标记一律失败;须 success 真值或 status ok 类或
        code 成功码,且无 error/degraded 冲突标记。"""
        if not isinstance(response, dict) or not response:
            return False
        if response.get('error') or response.get('error_message'):
            return False
        from core.bool_parsing import strict_bool, is_valid_bool_value
        for _k in ('degraded', 'stale'):
            if _k in response and response[_k] is not None and (
                    not is_valid_bool_value(response[_k])
                    or strict_bool(response[_k])):
                return False
        _positive = False
        if 'success' in response:
            if not is_valid_bool_value(response['success']) \
                    or not strict_bool(response['success']):
                return False
            _positive = True
        _status = response.get('status', response.get('state'))
        if _status is not None:
            if str(_status).strip().lower() not in (
                    'ok', 'success', 'succeeded', 'healthy', '200', 'up'):
                return False
            _positive = True
        _code = response.get('code')
        if _code is not None:
            if isinstance(_code, bool) or str(_code).strip() not in (
                    '0', '200', '00000'):
                return False
            _positive = True
        return _positive

    def _test_connection(self) -> bool:
        """测试连接"""
        try:
            # Ping测试
            ping_endpoint = self.config['api_endpoints']['ping']
            ping_response = self._request('GET', ping_endpoint, use_cache=False)

            if not self._ping_ok(ping_response):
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
        force_refresh = __import__('core.bool_parsing', fromlist=['strict_bool']).strict_bool(force_refresh, default=False)  # "false"/垃圾值不强制刷新
        try:
            def _valid_instruments(resp):
                if not isinstance(resp, dict) or not resp:
                    return False
                if resp.get('error') or resp.get('errors'):
                    return False
                from core.bool_parsing import strict_bool as _sb
                if _sb(resp.get('degraded')) or _sb(resp.get('partial')):
                    return False
                if 'success' in resp and not _sb(resp.get('success')):
                    return False
                if resp.get('code') is not None and str(resp.get('code')) not in ('0', '200', '00000'):
                    return False
                if resp.get('status') is not None and str(resp.get('status')).lower() not in ('ok', 'success', '200'):
                    return False
                return isinstance(resp.get('data'), list)
            # 检查缓存(毒化旧缓存不复用)
            current_time = time.time()
            if not force_refresh and _valid_instruments(self._instruments_info):
                if is_fresh_ts(self._instruments_info_time, self._instruments_info_ttl, now=current_time):
                    return __import__('copy').deepcopy(self._instruments_info)

            endpoint = self.config['api_endpoints']['instruments']
            response = self._request('GET', endpoint)

            if _valid_instruments(response):
                self._instruments_info = __import__('copy').deepcopy(response)
                self._instruments_info_time = current_time
                self.logger.info("获取文华财经合约信息成功")
                return __import__('copy').deepcopy(response)

            # error dict/结构错误不入缓存,标degraded
            self.last_error = str((response or {}).get('error') if isinstance(response, dict)
                                  else 'invalid_instruments_response')
            self.logger.warning(f"文华合约信息无效不入缓存: {self.last_error}")
            _out = self._get_mock_instruments_info()
            _out.update({'error': self.last_error, 'degraded': True})
            return _out

        except Exception as e:
            self.logger.error(f"获取合约信息失败: {e}")
            self.last_error = str(e)
            _out = self._get_mock_instruments_info()
            _out.update({'error': str(e), 'degraded': True})
            return _out

    def _get_mock_instruments_info(self) -> Dict[str, Any]:
        """获取模拟合约信息（用于测试或API不可用时）
        
        注意：因不同品种的乘数、最小变动价位、保证金率差异巨大，
        硬编码mock数据会产生错误数据，此处返回空列表。
        请确保API可用以获取准确的合约信息。
        """
        self.logger.warning("合约信息API不可用，不返回硬编码mock数据，以避免各品种乘数/保证金率等参数错误")
        return {'data': []}

    def get_symbol_list(self) -> pd.DataFrame:
        """获取合约列表(身份唯一/规格校验:冲突拒绝,缺失规格None披露不填10/1/0.1)"""
        try:
            instruments_info = self.get_instruments_info()
            if not instruments_info or 'data' not in instruments_info or instruments_info.get('degraded') or instruments_info.get('error'):
                return _empty_error_df(self, instruments_info.get('error') if isinstance(instruments_info, dict) else None)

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
                    rows = [r for r in rows if (r['symbol'], r['exchange']) not in _drop]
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
                    df.attrs['conflict_symbols'] = sorted(f'{a}@{b}' for a, b in conflicts)
                    df.attrs['missing_spec_count'] = missing_spec
                    df.attrs['invalid_spec_count'] = invalid_spec
                return df

            rows, seen, conflicts = [], {}, set()
            bad = missing_spec = invalid_spec = 0
            for inst in instruments_info['data']:
                if not isinstance(inst, dict):
                    bad += 1; continue
                symbol = inst.get('symbol'); exchange = inst.get('exchange')
                if not all(isinstance(x, str) and x.strip() for x in (symbol, exchange)):
                    bad += 1; continue
                row = {'symbol': symbol.strip(),
                       'commodity': inst.get('commodity', '') if isinstance(inst.get('commodity', ''), str) else '',
                       'contract': inst.get('contract', '') if isinstance(inst.get('contract', ''), str) else '',
                       'exchange': exchange.strip(),
                       'exchange_name': inst.get('exchange_name', '') if isinstance(inst.get('exchange_name', ''), str) else '',
                       'name': inst.get('name', '') if isinstance(inst.get('name', ''), str) else '',
                       'status': inst.get('status', '') if isinstance(inst.get('status', ''), str) else ''}
                for _f, _pos in (('multiplier', True), ('price_tick', True),
                                 ('margin_rate', False)):
                    _v, _e = _spec(inst.get(_f), positive=_pos)
                    row[_f] = _v
                    missing_spec += _e == 'missing'; invalid_spec += _e == 'invalid'
                _key = (row['symbol'], row['exchange'])
                _prev = seen.get(_key)
                if _prev is not None:
                    if _prev != row:
                        conflicts.add(_key)
                    else:
                        bad += 1
                    continue
                seen[_key] = row; rows.append(row)
            df = _finish(rows, bad, conflicts, missing_spec, invalid_spec, 'symbols_empty')
            if not df.empty:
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
            def _levels(rows, _desc):
                # 全档校验(含截断外):乱序/重复价/bool/隐藏交叉不放行;
                # 量不 int() 截断(1.9 不得变1),整数值才归一 int。
                if not isinstance(rows, list) or not rows or len(rows) > 10000:
                    raise ValueError('empty_or_oversized_side')
                out=[]
                for _row in rows:
                    if isinstance(_row, (str, bytes, dict)) \
                            or not isinstance(_row, (list, tuple)) or len(_row) < 2:
                        raise ValueError('bad level')
                    price, volume = _row[0], _row[1]
                    if isinstance(price,bool) or isinstance(volume,bool):
                        raise ValueError('bool level')
                    fp=float(price); fv=float(volume)
                    if fp!=fp or abs(fp)==float('inf') or fp<=0 or fv!=fv or abs(fv)==float('inf') or fv<0:
                        raise ValueError('nonfinite level')
                    out.append([fp, int(fv) if fv.is_integer() else fv])
                _prices=[x[0] for x in out]
                if len(set(_prices)) != len(_prices):
                    raise ValueError('duplicate price')
                if _prices != sorted(_prices, reverse=_desc):
                    raise ValueError('unordered side')
                return out
            _rsym = data.get('symbol')
            if _rsym is not None and str(_rsym).strip().upper() != str(symbol).strip().upper():
                self.last_error='depth_symbol_mismatch'; return {'error': self.last_error, 'degraded': True}
            if isinstance(_ts, bool):
                self.last_error='depth_timestamp_invalid_or_future'; return {'error': self.last_error, 'degraded': True}
            import pandas as _pd
            _ts_num = None
            if isinstance(_ts, str) and _ts.strip().replace('.', '', 1).replace('-', '', 1).isdigit():
                try:
                    _ts_num = float(_ts)
                except ValueError:
                    _ts_num = None
            _ts_eff = _ts_num if _ts_num is not None else _ts
            _ts_parsed = (_pd.to_datetime(_ts_eff, unit='ms', errors='coerce', utc=True)
                          if isinstance(_ts_eff,(int,float)) and not isinstance(_ts_eff,bool) and abs(_ts_eff)>1e11
                          else _pd.to_datetime(_ts_eff, errors='coerce', utc=True))
            from core.future_gate import moment_is_future as _mif221
            if pd.isna(_ts_parsed) or _mif221(_ts_parsed):
                self.last_error='depth_timestamp_invalid_or_future'; return {'error': self.last_error, 'degraded': True}
            try:
                _all_bids = _levels(data.get('bids'), True)
                _all_asks = _levels(data.get('asks'), False)
            except (ValueError, TypeError) as _e213:
                self.last_error = f'depth_invalid:{_e213}'
                return {'error': self.last_error, 'degraded': True}
            if _all_bids[0][0] >= _all_asks[0][0]:
                self.last_error='crossed_book'; return {'error': self.last_error, 'degraded': True}
            # 极旧盘口标 stale/degraded,不冒充新鲜;level 真截断并披露
            from plugins.data_sources.crypto._kline_validation import depth_timestamp_flags as _dtf213
            _flags213 = _dtf213(_ts_eff)
            _trunc213 = len(_all_bids) > level or len(_all_asks) > level
            depth_data = {
                'symbol': symbol,
                'bids': _all_bids[:level],
                'asks': _all_asks[:level],
                'timestamp': _ts,
                'received_at': int(time.time() * 1000),
                'stale': _flags213['stale'],
                'stale_unknown': _flags213['stale_unknown'],
                'timestamp_status': _flags213['timestamp_status'],
                'timestamp_age_seconds': _flags213['timestamp_age_seconds'],
                'requested_level': level,
                'truncated': _trunc213,
                'partial': _trunc213,
                'degraded': bool(_flags213['degraded'] or _trunc213),
            }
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
