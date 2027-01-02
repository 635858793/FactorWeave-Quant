"""
加密货币通用数据源插件（生产级）

提供多交易所统一接口的数字货币数据获取功能，支持：
- 多交易所数据聚合（Binance, OKX, Coinbase等）
- 智能交易所选择和故障转移
- 主流数字货币实时价格
- 历史K线数据（多周期）
- 市场深度数据
- 交易对信息
- 24小时统计数据

技术特性：
- 异步初始化（快速启动）
- HTTP连接池（高并发）
- 多交易所负载均衡
- 智能限流（根据交易所自适应）
- 自动重试和故障转移
- LRU缓存（提升性能）
- 健康检查（自动熔断）

作者: FactorWeave-Quant 开发团队
版本: 2.0.0 (生产级)
日期: 2025-10-18
"""

from core.bool_parsing import strict_bool
import time
import json
from typing import Dict, List, Optional, Any, Callable
from datetime import datetime, timedelta
import pandas as pd
from loguru import logger

# 导入模板基类
import sys
from pathlib import Path

# 使用相对导入templates（避免sys.path操作）
from plugins.data_sources.templates.http_api_plugin_template import HTTPAPIPluginTemplate
from plugins.http_response_cap import response_json_capped
from core.plugin_types import PluginType, AssetType, DataType

logger = logger.bind(module=__name__)


class CryptoUniversalPlugin(HTTPAPIPluginTemplate):
    """
    加密货币通用数据源插件（生产级）

    提供统一接口访问多个加密货币交易所，
    支持智能路由、负载均衡和故障转移。

    继承自HTTPAPIPluginTemplate，获得：
    - 异步初始化
    - 连接池管理
    - 智能重试
    - 限流控制
    - 缓存优化
    - 健康检查
    """

    def __init__(self):
        """初始化加密货币通用插件"""
        # 插件基本信息（在super().__init__()之前定义，因为父类会调用_get_default_config）
        self.plugin_id = "data_sources.crypto.crypto_universal_plugin"
        self.name = "加密货币通用数据源"
        self.version = "2.0.0"
        self.description = "提供多交易所统一接口的数字货币数据，支持智能路由和故障转移，生产级实现"
        self.author = "FactorWeave-Quant 开发团队"

        # 插件类型标识
        self.plugin_type = PluginType.DATA_SOURCE_CRYPTO

        # 通用配置（在super().__init__()之前定义）
        self.UNIVERSAL_CONFIG = {
            # 默认base_url（使用Binance作为默认）
            'base_url': 'https://api.binance.com',

            # 支持的交易所列表
            'exchanges': {
                'binance': {
                    'enabled': True,
                    'priority': 1,  # 优先级（越小越高）
                    'weight': 0.4,  # 权重
                    'base_url': 'https://api.binance.com',
                    'rate_limit': 1200,
                },
                'okx': {
                    'enabled': True,
                    'priority': 2,
                    'weight': 0.3,
                    'base_url': 'https://www.okx.com',
                    'rate_limit': 600,
                },
                'coinbase': {
                    'enabled': True,
                    'priority': 4,
                    'weight': 0.1,
                    'base_url': 'https://api.exchange.coinbase.com',
                    'rate_limit': 600,
                },
            },

            # 路由策略
            'routing_strategy': 'weighted_random',  # 'priority', 'round_robin', 'weighted_random', 'health_based'

            # 故障转移配置
            'failover_enabled': True,
            'max_failover_attempts': 3,
            'failover_cooldown': 60,  # 秒

            # 数据一致性配置
            'enable_cross_validation': False,  # 是否开启跨交易所数据验证
            'validation_threshold': 0.01,  # 数据差异阈值（1%）

            # 符号映射（不同交易所的符号格式可能不同）
            'symbol_mapping': {
                'BTC': ['BTCUSDT', 'BTC-USDT', 'btcusdt', 'BTC-USD'],
                'ETH': ['ETHUSDT', 'ETH-USDT', 'ethusdt', 'ETH-USD'],
                'BNB': ['BNBUSDT', 'BNB-USDT', 'bnbusdt'],
            },

            # 限流配置（全局）
            'rate_limit_per_minute': 2400,  # 所有交易所总和
            'rate_limit_per_second': 40,

            # 重试配置
            'max_retries': 3,
            'retry_backoff_factor': 0.5,

            # 超时配置
            'timeout': 30,

            # 连接池配置
            'pool_connections': 20,  # 更大的连接池以支持多交易所
            'pool_maxsize': 20,

            # 缓存配置
            'cache_enabled': True,
            'cache_ttl': 60,  # 缓存1分钟

            # API端点（各交易所 REST 路径，R275 扩展：真实数据获取替代占位实现）
            'api_endpoints': {
                'binance_klines': '/api/v3/klines',
                'binance_ticker': '/api/v3/ticker/price',
                'okx_candles': '/api/v5/market/candles',
                'okx_ticker': '/api/v5/market/ticker',
                'coinbase_candles': '/products/{product_id}/candles',
                'coinbase_ticker': '/products/{product_id}/ticker',
            },
        }

        # 调用父类初始化（在UNIVERSAL_CONFIG定义之后）
        super().__init__()

        # 合并配置
        self.DEFAULT_CONFIG.update(self.UNIVERSAL_CONFIG)

        # 主要交易对（标准化格式）
        self.major_symbols = [
            'BTCUSDT', 'ETHUSDT', 'BNBUSDT', 'ADAUSDT', 'XRPUSDT',
            'DOGEUSDT', 'DOTUSDT', 'UNIUSDT', 'LTCUSDT', 'LINKUSDT',
            'BCHUSDT', 'XLMUSDT', 'VETUSDT', 'ETCUSDT', 'THETAUSDT'
        ]

        # 交易所健康状态跟踪
        self._exchange_health = {}
        for exchange in self.UNIVERSAL_CONFIG['exchanges'].keys():
            self._exchange_health[exchange] = {
                'available': False,  # 未探活不假设可用
                'last_check': 0,
                'success_count': 0,
                'failure_count': 0,
                'avg_response_time': 0,
                'health_score': 0.0  # 未探活零分
            }

        # 当前使用的交易所（轮询策略）
        self._current_exchange_index = 0

    def _get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        config = super()._get_default_config()
        if hasattr(self, 'UNIVERSAL_CONFIG'):
            config.update(self.UNIVERSAL_CONFIG)
        return config

    def _get_default_headers(self) -> Dict[str, str]:
        """获取默认请求头"""
        return {
            'User-Agent': f'FactorWeave-Quant-Universal/{self.version}',
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        }

    def _test_connection(self) -> bool:
        """测试连接（测试所有启用的交易所）"""
        try:
            enabled_exchanges = [
                name for name, config in self.config['exchanges'].items()
                if strict_bool(config.get('enabled', False))
            ]

            if not enabled_exchanges:
                self.logger.error("没有启用的交易所")
                return False

            successful = 0
            for exchange in enabled_exchanges:
                if self._test_exchange_connection(exchange):
                    successful += 1
                    self.logger.info(f"交易所 {exchange} 连接成功")
                else:
                    self.logger.warning(f"交易所 {exchange} 连接失败")

            # 只要有一个交易所连接成功即可
            if successful > 0:
                self.logger.info(f"通用插件连接成功，{successful}/{len(enabled_exchanges)} 个交易所可用")
                return True

            return False

        except Exception as e:
            self.logger.error(f"测试连接失败: {e}")
            return False

    def _test_exchange_connection(self, exchange: str) -> bool:
        """测试单个交易所连接"""
        # R248: 原实现恒返回 True（"这里简化处理"），导致 connect 验证形同虚设。
        # 改为对交易所 base_url 发起真实 HTTP 探测：服务器可达（无异常）即成功。
        try:
            exchange_config = self.config.get('exchanges', {}).get(exchange)
            if not exchange_config:
                self.logger.warning(f"交易所 {exchange} 无配置")
                return False

            base_url = exchange_config.get('base_url')
            if not base_url:
                self.logger.warning(f"交易所 {exchange} 未配置 base_url")
                return False

            if self.session is None:
                import requests
                self.session = requests.Session()

            response = self.session.get(base_url, timeout=10, stream=True, allow_redirects=False)
            response.close()  # 只看状态码,不物化响应体
            self.logger.info(f"交易所 {exchange} HTTP {response.status_code}")
            # 403/451/429/500 不是连接成功: 假健康会让死源留在候选首位
            _ok = response.status_code == 200
            self._update_exchange_health(exchange, success=_ok)
            return _ok

        except Exception as e:
            self.logger.error(f"交易所 {exchange} 连接测试失败: {e}")
            return False

    def _sign_request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict] = None,
        data: Optional[Dict] = None
    ) -> Dict:
        """
        请求签名（根据交易所动态签名）
        """
        # 通用插件不需要签名（使用公共API）
        return params or {}

    def _select_exchange(
        self,
        symbol: Optional[str] = None,
        preferred_exchange: Optional[str] = None
    ) -> str:
        """
        选择交易所

        Args:
            symbol: 交易对
            preferred_exchange: 首选交易所

        Returns:
            str: 交易所名称
        """
        strategy = self.config.get('routing_strategy', 'weighted_random')

        # 指定源: 启用即 honoured(未探活也打指定源, 不串扰到默认源);
        # 已禁用指定源拒绝复活, 返回 None 让上层报失败
        if preferred_exchange:
            _cfg = self.config.get('exchanges', {}).get(preferred_exchange)
            if _cfg and strict_bool(_cfg.get('enabled', False)):
                return preferred_exchange
            self.logger.error(f"指定交易所 {preferred_exchange} 未启用/无配置, 拒绝改道默认源")
            return None

        # 获取可用的交易所列表
        available_exchanges = [
            name for name, config in self.config.get('exchanges', {}).items()
            if strict_bool(config.get('enabled', False)) and self._is_exchange_healthy(name)
        ]

        if not available_exchanges:
            # 未探活的启用源可作 bootstrap 候选(取数结果会记健康);
            # 全部已探活且不健康时返回 None, 禁止默认 binance 复活禁用/故障源
            _unchecked = [n for n, c in self.config.get('exchanges', {}).items()
                          if strict_bool(c.get('enabled', False))
                          and not self._exchange_health.get(n, {}).get('last_check')]
            if _unchecked:
                return min(_unchecked, key=lambda x: self.config['exchanges'][x].get('priority', 999))
            self.logger.error("没有可用的交易所")
            return None

        # 根据策略选择
        if strategy == 'priority':
            # 按优先级选择
            return min(available_exchanges,
                       key=lambda x: self.config['exchanges'][x].get('priority', 999))

        elif strategy == 'round_robin':
            # 轮询选择
            exchange = available_exchanges[self._current_exchange_index % len(available_exchanges)]
            self._current_exchange_index += 1
            return exchange

        elif strategy == 'weighted_random':
            # 加权随机选择
            import random
            weights = [self.config['exchanges'][ex].get('weight', 0.25) for ex in available_exchanges]
            return random.choices(available_exchanges, weights=weights)[0]

        elif strategy == 'health_based':
            # 基于健康分数选择
            return max(available_exchanges,
                       key=lambda x: self._exchange_health[x]['health_score'])

        else:
            return available_exchanges[0]

    def _is_exchange_healthy(self, exchange: str) -> bool:
        """检查交易所是否健康"""
        health = self._exchange_health.get(exchange, {})
        if not (health.get('available', False) and health.get('health_score', 0) > 0.3): return False
        _lc=health.get('last_check')
        if _lc is None: return False
        try:
            from datetime import datetime as _dt
            _age=(_dt.now()-_lc).total_seconds() if hasattr(_lc,'timestamp') else None
            if _age is None:
                import time as _t; _age=_t.time()-float(_lc)
        except Exception: return False
        return -60 <= _age <= 300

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

    def get_symbol_list(self, exchange: Optional[str] = None) -> pd.DataFrame:
        """
        获取交易对列表（从所有交易所聚合）

        Args:
            exchange: 指定交易所（可选）

        Returns:
            pd.DataFrame: 交易对列表
        """
        try:
            if exchange:
                _cfg = self.config.get('exchanges', {}).get(exchange)
                if not _cfg or not strict_bool(_cfg.get('enabled', False)):
                    self.last_error = f'exchange_not_enabled:{exchange}'
                    _e = pd.DataFrame(); _e.attrs['error'] = self.last_error; return _e
                exchanges = [exchange]
            else:
                exchanges = [
                    name for name, config in self.config['exchanges'].items()
                    if strict_bool(config.get('enabled', False))
                ]

            # 无逐交易所 symbols 真查询实现: 硬编码清单不得冒充各所活跃列表
            self.last_error = 'symbol_list_not_implemented'
            self.logger.error("交易对列表未接交易所API, 拒绝以硬编码清单冒充活跃列表")
            _e = pd.DataFrame(); _e.attrs['error'] = self.last_error; return _e
            all_symbols = []
            df = pd.DataFrame(all_symbols)

            # 去重
            if not df.empty:
                df = df.drop_duplicates(subset=['symbol', 'exchange'])

            self.logger.info(f"获取交易对列表成功，共 {len(df)} 个")
            return df

        except Exception as e:
            self.logger.error(f"获取交易对列表失败: {e}")
            self.last_error = str(e)
            _empty_df = pd.DataFrame(); _empty_df.attrs['error'] = str(e); return _empty_df

    def get_kdata(
        self,
        symbol: str,
        interval: str = 'daily',
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        limit: int = 500,
        exchange: Optional[str] = None
    ) -> pd.DataFrame:
        """
        获取K线数据（带故障转移）

        Args:
            symbol: 交易对
            interval: 周期
            start_date: 开始日期
            end_date: 结束日期
            limit: 数据条数
            exchange: 指定交易所（可选）

        Returns:
            pd.DataFrame: K线数据
        """
        # 参数错误不记交易所健康、不failover
        if isinstance(limit,bool) or not isinstance(limit,int) or not (1<=limit<=200000):
            self.last_error='invalid_limit'
            _e=pd.DataFrame(); _e.attrs['error']=self.last_error; return _e
        if interval not in ('1m','5m','15m','30m','60m','1h','2h','4h','6h','8h','12h','1H','2H','4H','6H','8H','12H','1d','daily','D','1w','weekly','W','1M','monthly','M','1','5','15','30','60'):
            self.last_error='invalid_interval'
            _e=pd.DataFrame(); _e.attrs['error']=self.last_error; return _e
        try:
            selected_exchange = self._select_exchange(symbol, exchange)
            if selected_exchange is None:
                self.last_error = 'no_available_exchange'
                _e = pd.DataFrame(); _e.attrs['error'] = self.last_error; return _e
            attempts = 0
            max_attempts = self.config.get('max_failover_attempts', 3)
            if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not (1 <= max_attempts <= 10):
                self.last_error = 'invalid_max_failover_attempts'
                _e = pd.DataFrame(); _e.attrs['error'] = self.last_error; return _e

            while attempts < max_attempts:
                try:
                    self.logger.info(f"从 {selected_exchange} 获取 {symbol} K线数据")

                    # R275 扩展：真实数据获取（替代占位实现）
                    df = self._fetch_kline_from_exchange(
                        selected_exchange, symbol, interval,
                        start_date, end_date, limit)

                    if df is not None and not df.empty:
                        self._update_exchange_health(selected_exchange, success=True)
                        return df

                    # 返回空数据也视为本次交易所不可用，尝试故障转移
                    self.logger.warning(f"从 {selected_exchange} 获取 {symbol} K线为空")
                    self._update_exchange_health(selected_exchange, success=False)
                    if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.config.get('failover_enabled', True), default=True):
                        attempts += 1
                        selected_exchange = self._select_exchange(symbol, None)
                        if selected_exchange is None:
                            break
                        self.logger.info(f"故障转移到 {selected_exchange}，尝试 {attempts}/{max_attempts}")
                    else:
                        break

                except Exception as e:
                    self.logger.warning(f"从 {selected_exchange} 获取数据失败: {e}")
                    self._update_exchange_health(selected_exchange, success=False)

                    # 尝试故障转移
                    if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(self.config.get('failover_enabled', True), default=True):
                        attempts += 1
                        selected_exchange = self._select_exchange(symbol, None)
                        if selected_exchange is None:
                            break
                        self.logger.info(f"故障转移到 {selected_exchange}，尝试 {attempts}/{max_attempts}")
                    else:
                        break

            self.last_error='empty_kline_all_exchanges'
            _e=pd.DataFrame(); _e.attrs['error']=self.last_error; return _e

        except Exception as e:
            self.logger.error(f"获取K线数据失败 {symbol}: {e}")
            self.last_error = str(e)
            _empty_df = pd.DataFrame(); _empty_df.attrs['error'] = str(e); return _empty_df

    def get_real_time_price(
        self,
        symbols: Optional[List[str]] = None,
        exchange: Optional[str] = None
    ) -> pd.DataFrame:
        """
        获取实时价格（带故障转移）

        Args:
            symbols: 交易对列表
            exchange: 指定交易所（可选）

        Returns:
            pd.DataFrame: 实时价格数据
        """
        try:
            if symbols is None:
                symbols = self.major_symbols
            # 字符串逐字拆=请求放大+假成功;须list[str]去重封顶
            if isinstance(symbols, (str, bytes)) or not isinstance(symbols, (list, tuple)):
                self.last_error = 'symbols_must_be_list'
                _e = pd.DataFrame(); _e.attrs['error'] = self.last_error; return _e
            symbols = list(dict.fromkeys(
                x.strip() for x in symbols if isinstance(x, str) and x.strip()))
            if not symbols or len(symbols) > 500:
                self.last_error = 'symbols_empty_or_too_many'
                _e = pd.DataFrame(); _e.attrs['error'] = self.last_error; return _e

            selected_exchange = self._select_exchange(None, exchange)
            if selected_exchange is None:
                self.last_error = 'no_available_exchange'
                _e = pd.DataFrame(); _e.attrs['error'] = self.last_error; return _e

            # R275 扩展：真实价格获取（替代占位实现 price=0.0）
            self.logger.info(f"从 {selected_exchange} 获取实时价格")

            prices_data = []
            _ok = 0
            for symbol in symbols:
                try:
                    price = self._fetch_price_from_exchange(selected_exchange, symbol)
                    import math as _m
                    if price is None or isinstance(price, bool) or not _m.isfinite(float(price)) or float(price) <= 0:
                        raise ValueError('invalid price')
                    price = float(price)
                    _ok += 1
                    prices_data.append({
                        'symbol': symbol, 'price': price,
                        'exchange': selected_exchange,
                        'timestamp': None, 'fetched_at': datetime.now(),
                        'error': None,
                    })
                except Exception as e:
                    self.logger.warning(f"从 {selected_exchange} 获取 {symbol} 实时价格失败: {e}")
                    prices_data.append({
                        'symbol': symbol, 'price': None,
                        'exchange': selected_exchange,
                        'timestamp': None, 'fetched_at': datetime.now(),
                        'error': type(e).__name__,
                    })
            # 健康按成功记: 零成功记 failure, 不全军覆没刷健康
            self._update_exchange_health(selected_exchange, success=_ok > 0)

            df = pd.DataFrame(prices_data)
            _failed = len(symbols) - _ok
            if _failed:
                df.attrs['partial'] = True
                df.attrs['degraded'] = 'partial_price_failure'
                df.attrs['failed_count'] = _failed
            if _ok == 0:
                df.attrs['error'] = 'all_price_fetch_failed'
            return df

        except Exception as e:
            self.logger.error(f"获取实时价格失败: {e}")
            self.last_error = str(e)
            _empty_df = pd.DataFrame(); _empty_df.attrs['error'] = str(e); return _empty_df

    # ---------- R275 扩展：真实数据获取辅助方法 ----------

    def _get_interval_mapping(self, exchange: str) -> Dict[str, Any]:
        """各交易所周期映射（系统标准键 -> 交易所周期）"""
        mappings = {
            'binance': {
                '1m': '1m', '5m': '5m', '15m': '15m', '30m': '30m', '60m': '1h',
                '1h': '1h', '2h': '2h', '4h': '4h', '6h': '6h', '8h': '8h', '12h': '12h',
                '1d': '1d', 'daily': '1d', 'D': '1d',
                '1w': '1w', 'weekly': '1w', 'W': '1w',
                '1M': '1M', 'monthly': '1M', 'M': '1M',
                # 系统标准数字/简写键
                '1': '1m', '5': '5m', '15': '15m', '30': '30m', '60': '1h',
                '1H': '1h', '2H': '2h', '4H': '4h', '6H': '6h', '8H': '8h', '12H': '12h',
            },
            'okx': {
                '1m': '1m', '5m': '5m', '15m': '15m', '30m': '30m', '60m': '1H',
                '1h': '1H', '1H': '1H', '2H': '2H', '4H': '4H',
                '6H': '6H', '8H': '8H', '12H': '12H',
                'D': '1D', '1d': '1D', 'daily': '1D',
                'W': '1W', '1w': '1W', 'weekly': '1W',
                'M': '1M', '1M': '1M', 'monthly': '1M',
                '1': '1m', '5': '5m', '15': '15m', '30': '30m', '60': '1H',
            },
            'coinbase': {
                '1m': 60, '5m': 300, '15m': 900, '30m': 1800, '60m': 3600,
                '1h': 3600, '1H': 3600, '2H': 7200, '4H': 14400,
                '6H': 21600, '8H': 28800, '12H': 43200,
                'D': 86400, '1d': 86400, 'daily': 86400,
                'W': 604800, '1w': 604800, 'weekly': 604800,
                'M': 2592000, '1M': 2592000, 'monthly': 2592000,
                '1': 60, '5': 300, '15': 900, '30': 1800, '60': 3600,
            },
        }
        # 允许配置覆盖
        configured = self.config.get('interval_mapping', {}) if hasattr(self, 'config') else {}
        base = mappings.get(exchange, mappings['binance'])
        if configured:
            base = dict(base)
            base.update(configured)
        return base

    @staticmethod
    def _build_symbol(exchange: str, symbol: str) -> str:
        """显式 base/quote 解析:无法无歧义映射就抛错,不改报价货币身份。"""
        sym = str(symbol).strip().upper()
        if not sym:
            raise ValueError('empty symbol')
        quotes = ('USDT', 'USDC', 'USD', 'BTC', 'ETH')
        if '-' in sym or '/' in sym:
            sep = '-' if '-' in sym else '/'
            base, _, quote = sym.partition(sep)
        else:
            base, quote = sym, None
            for q in quotes:
                if sym.endswith(q) and len(sym) > len(q):
                    base, quote = sym[:-len(q)], q
                    break
        if not base or not base.isalnum():
            raise ValueError(f'invalid symbol: {symbol!r}')
        default_quote = {'binance': 'USDT', 'okx': 'USDT', 'coinbase': 'USD'}.get(exchange)
        if default_quote is None:
            raise ValueError(f'unsupported exchange: {exchange}')
        quote = quote or default_quote
        allowed = {'binance': {'USDT','USDC','USD','BTC','ETH'},
                   'okx': {'USDT','USDC','USD','BTC','ETH'},
                   'coinbase': {'USD','USDC'}}[exchange]
        if quote not in allowed:
            raise ValueError(f'{exchange} 不支持报价货币 {quote},拒绝改身份映射')
        return f"{base}{quote}" if exchange == 'binance' else f"{base}-{quote}"

    def _session_get_json(self, url: str, params: Optional[Dict] = None) -> Any:
        """发送 GET 请求并解析 JSON（复用模板 session）"""
        if not self.session:
            self.logger.error("Session未初始化")
            return None
        try:
            self._rate_limit_check()
            start_time = time.time()
            response = self.session.get(
                url, params=params,
                timeout=self.config.get('timeout', 30), stream=True, allow_redirects=False)
            if 300 <= response.status_code < 400:
                raise Exception(f'重定向拒绝(不跟随3xx): HTTP {response.status_code}')
            response.raise_for_status()
            result = response_json_capped(response)  # 流式封顶10MiB,超限抛错走error路径
            self._record_request(success=True, response_time=time.time() - start_time)
            return result
        except Exception as e:
            self.logger.error(f"请求失败 {url}: {e}")
            self._record_request(success=False)
            return None

    @staticmethod
    def _finalize_kline(df, start_date, end_date, limit):
        """统一升序+区间裁剪+限量+覆盖披露:历史请求不拿区间外数据冒充。"""
        if df is None or df.empty:
            return df
        import numpy as _np
        from core.future_gate import axis_has_future as _ahf221
        _bad = df.index.isna().any() or df.index.duplicated().any() \
            or _ahf221(pd.to_datetime(df.index, errors='coerce'))
        for _c in ('open','high','low','close'):
            if _c not in df.columns:
                _bad = True; break
            _v = pd.to_numeric(df[_c], errors='coerce')
            if _v.isna().any() or not _np.isfinite(_v.astype(float)).all() or (_v <= 0).any():
                _bad = True; break
        if not _bad:
            _o,_h,_l,_c = (pd.to_numeric(df[x], errors='coerce') for x in ('open','high','low','close'))
            _bad = not ((_h>=_l)&(_h>=_o)&(_h>=_c)&(_l<=_o)&(_l<=_c)).all()
            if 'volume' in df.columns:
                _v = pd.to_numeric(df['volume'], errors='coerce')
                _bad = _bad or _v.isna().any() or not _np.isfinite(_v.astype(float)).all() or (_v < 0).any()
        if _bad:
            _e = pd.DataFrame(); _e.attrs['error'] = 'invalid_kline_rows'; return _e
        df = df.sort_index()
        if start_date is not None:
            df = df[df.index >= pd.Timestamp(start_date)]
        if end_date is not None:
            df = df[df.index <= pd.Timestamp(end_date)]
        partial = False
        if start_date is not None and (df.empty or (df.index.min() - pd.Timestamp(start_date)).days > 2):
            partial = True
        if end_date is not None and (df.empty or (pd.Timestamp(end_date) - df.index.max()).days > 2):
            partial = True
        if isinstance(limit,bool) or not isinstance(limit,int) or limit<=0:
            df = df.iloc[0:0]
        elif len(df) > int(limit):
            df = df.tail(int(limit))
            if start_date is not None:
                partial = True  # 区间超限量被截断
        df.attrs['partial'] = partial
        df.attrs['coverage'] = {
            'requested_start': str(start_date) if start_date else None,
            'requested_end': str(end_date) if end_date else None,
            'actual_start': str(df.index.min()) if len(df) else None,
            'actual_end': str(df.index.max()) if len(df) else None,
            'bars': int(len(df)), 'partial': partial}
        return df

    def _fetch_kline_from_exchange(
        self, exchange: str, symbol: str, interval: str,
        start_date: Optional[datetime], end_date: Optional[datetime],
        limit: int
    ) -> pd.DataFrame:
        """从指定交易所获取 K 线并统一为 datetime 索引 DataFrame（升序）"""
        exchange_cfg = self.config.get('exchanges', {}).get(exchange, {})
        base_url = exchange_cfg.get('base_url')
        if not base_url:
            self.logger.error(f"交易所 {exchange} 未配置 base_url")
            return pd.DataFrame()
        endpoints = self.config.get('api_endpoints', {})
        iv_map = self._get_interval_mapping(exchange)
        iv = iv_map.get(interval)
        if iv is None:
            self.logger.error(f"未知K线周期 {interval!r}({exchange}),拒绝静默降级日线")
            _empty = pd.DataFrame()
            _empty.attrs['error'] = f'unsupported_interval:{interval}'
            return _empty
        sym = self._build_symbol(exchange, symbol)

        try:
            if exchange == 'binance':
                params = {'symbol': sym, 'interval': iv, 'limit': min(limit if isinstance(limit,int) and not isinstance(limit,bool) and limit>0 else 0, 1000)}
                if start_date:
                    params['startTime'] = int(start_date.timestamp() * 1000)
                if end_date:
                    params['endTime'] = int(end_date.timestamp() * 1000)
                data = self._session_get_json(f"{base_url}{endpoints['binance_klines']}", params)
                if not data:
                    return pd.DataFrame()
                df = pd.DataFrame(data, columns=[
                    'open_time', 'open', 'high', 'low', 'close', 'volume',
                    'close_time', 'quote_volume', 'count', 'taker_buy_volume',
                    'taker_buy_quote_volume', 'ignore'])
                df['datetime'] = pd.to_datetime(df['open_time'].astype(int), unit='ms')
                for col in ['open', 'high', 'low', 'close', 'volume', 'quote_volume']:
                    df[col] = pd.to_numeric(df[col], errors='coerce')
                df = df.set_index('datetime')
                return self._finalize_kline(df[['open', 'high', 'low', 'close', 'volume']], start_date, end_date, limit)

            elif exchange == 'okx':
                params = {'instId': sym, 'bar': iv, 'limit': min(limit if isinstance(limit,int) and not isinstance(limit,bool) and limit>0 else 0, 300)}
                body = self._session_get_json(f"{base_url}{endpoints['okx_candles']}", params)
                if not body or body.get('code') != '0':
                    self.logger.warning(f"OKX 返回异常: {body}")
                    return pd.DataFrame()
                rows = list(body.get('data', []))
                rows.reverse()  # OKX 倒序（最新在前）→ 转升序
                if not rows:
                    return pd.DataFrame()
                df = pd.DataFrame(rows, columns=[
                    'ts', 'open', 'high', 'low', 'close', 'volume',
                    'volCcy', 'volCcyQuote', 'confirm'])
                df['datetime'] = pd.to_datetime(df['ts'].astype(int), unit='ms')
                for col in ['open', 'high', 'low', 'close', 'volume']:
                    df[col] = pd.to_numeric(df[col], errors='coerce')
                df = df.set_index('datetime')
                return self._finalize_kline(df[['open', 'high', 'low', 'close', 'volume']], start_date, end_date, limit)

            elif exchange == 'coinbase':
                params = {'granularity': int(iv)}
                if start_date:
                    params['start'] = start_date.isoformat()
                if end_date:
                    params['end'] = end_date.isoformat()
                endpoint = endpoints['coinbase_candles'].format(product_id=sym)
                data = self._session_get_json(f"{base_url}{endpoint}", params)
                if not data:
                    return pd.DataFrame()
                df = pd.DataFrame(data, columns=['time', 'low', 'high', 'open', 'close', 'volume'])
                df['datetime'] = pd.to_datetime(df['time'].astype(int), unit='s')
                for col in ['open', 'high', 'low', 'close', 'volume']:
                    df[col] = pd.to_numeric(df[col], errors='coerce')
                df = df.set_index('datetime')
                return self._finalize_kline(df[['open', 'high', 'low', 'close', 'volume']], start_date, end_date, limit)

            else:
                self.logger.error(f"不支持的交易所: {exchange}")
                return pd.DataFrame()

        except Exception as e:
            self.logger.error(f"从 {exchange} 获取 {symbol} K线失败: {e}")
            self.last_error = str(e)
            _empty_df = pd.DataFrame(); _empty_df.attrs['error'] = str(e); return _empty_df

    def _fetch_price_from_exchange(self, exchange: str, symbol: str) -> Optional[float]:
        """从指定交易所获取单个交易对实时价格"""
        exchange_cfg = self.config.get('exchanges', {}).get(exchange, {})
        base_url = exchange_cfg.get('base_url')
        if not base_url:
            return None
        endpoints = self.config.get('api_endpoints', {})
        sym = self._build_symbol(exchange, symbol)

        def _price(v):
            # iter178: bool价变1.0/垃圾字符串不得冒充实时价
            if isinstance(v,bool) or v is None:
                return None
            try:
                import math as _m
                f=float(v)
            except (TypeError,ValueError):
                return None
            return f if _m.isfinite(f) and f>0 else None
        try:
            if exchange == 'binance':
                body = self._session_get_json(
                    f"{base_url}{endpoints['binance_ticker']}", {'symbol': sym})
                if not body or str(body.get('symbol','')).upper() != str(sym).upper():
                    return None  # iter178 回执身份不核错票
                return _price(body.get('price'))

            elif exchange == 'okx':
                body = self._session_get_json(
                    f"{base_url}{endpoints['okx_ticker']}", {'instId': sym})
                if body and body.get('code') == '0' and body.get('data'):
                    _row=body['data'][0]
                    if str(_row.get('instId','')).upper() != str(sym).upper():
                        return None
                    return _price(_row.get('last'))
                return None

            elif exchange == 'coinbase':
                endpoint = endpoints['coinbase_ticker'].format(product_id=sym)
                body = self._session_get_json(f"{base_url}{endpoint}")
                if body and body.get('product_id') is not None and str(body['product_id']).upper() != str(sym).upper():
                    return None
                return _price(body.get('price')) if body else None

            return None
        except Exception as e:
            self.logger.error(f"从 {exchange} 获取 {symbol} 价格失败: {e}")
            return None

    def _update_exchange_health(self, exchange: str, success: bool):
        """更新交易所健康状态"""
        if exchange not in self._exchange_health:
            return

        health = self._exchange_health[exchange]
        health['last_check'] = time.time()

        if success:
            health['success_count'] += 1
            health['available'] = True
        else:
            health['failure_count'] += 1
            health['available'] = False

        # 计算健康分数（简单的成功率）
        total = health['success_count'] + health['failure_count']
        if total > 0:
            health['health_score'] = health['success_count'] / total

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
            data_type: 数据类型
            start_date: 开始日期
            end_date: 结束日期
            **kwargs: 其他参数

        Returns:
            Any: 数据
        """
        try:
            exchange = kwargs.get('exchange', None)

            if data_type in ['kline', 'historical_kline']:
                return self.get_kdata(
                    symbol=symbol,
                    interval=kwargs.get('interval', 'daily'),
                    start_date=start_date,
                    end_date=end_date,
                    limit=kwargs.get('limit', 500),
                    exchange=exchange
                )

            elif data_type in ['realtime', 'real_time_quote']:
                symbols = kwargs.get('symbols', [symbol])
                return self.get_real_time_price(symbols, exchange)

            elif data_type == 'symbol_list':
                return self.get_symbol_list(exchange)

            else:
                raise ValueError(f"不支持的数据类型: {data_type}")

        except Exception as e:
            self.logger.error(f"获取数据失败 {symbol} ({data_type}): {e}")
            return None

    def get_statistics(self) -> Dict[str, Any]:
        """获取统计信息"""
        # 聚合所有交易所的健康状态
        exchange_stats = {}
        for exchange, health in self._exchange_health.items():
            exchange_stats[exchange] = {
                'available': health['available'],
                'success_count': health['success_count'],
                'failure_count': health['failure_count'],
                'health_score': health['health_score']
            }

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
            'plugin_state': self.plugin_state.value if hasattr(self, 'plugin_state') else 'unknown',
            'exchanges': exchange_stats,
            'routing_strategy': self.config.get('routing_strategy', 'weighted_random')
        }


# 插件工厂函数
def create_plugin() -> CryptoUniversalPlugin:
    """创建插件实例"""
    return CryptoUniversalPlugin()


# 插件元数据
PLUGIN_METADATA = {
    "name": "加密货币通用数据源",
    "version": "2.0.0",
    "description": "提供多交易所统一接口的数字货币数据，支持智能路由和故障转移，生产级实现",
    "author": "FactorWeave-Quant 开发团队",
    "plugin_type": "data_source_crypto",
    "asset_types": ["crypto"],
    "data_types": ["historical_kline", "real_time_quote", "market_depth", "trade_tick"],
    "exchanges": ["binance", "okx", "coinbase", "multi"],
    "production_ready": True,
    "features": [
        "async_initialization",
        "connection_pool",
        "multi_exchange_support",
        "intelligent_routing",
        "failover",
        "load_balancing",
        "rate_limiting",
        "intelligent_retry",
        "lru_cache",
        "health_check",
        "circuit_breaker"
    ]
}
