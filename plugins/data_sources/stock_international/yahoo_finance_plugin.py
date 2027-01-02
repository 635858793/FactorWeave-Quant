from loguru import logger
"""
Yahoo Finance数据源插件示例（V2 对齐）

- 采用 core.data_source_extensions.IDataSourcePlugin 接口
- 移除旧装饰器与旧接口依赖
- 配置通过 initialize(config) 注入
"""

import pandas as pd
import requests
from typing import Dict, Any, Optional, List
from datetime import datetime, timedelta
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QLabel, QLineEdit, QFormLayout, QPushButton, QTextEdit

from core.data_source_data_models import StockInfo, KlineData, MarketData, QueryParams
from core.data_source_extensions import IDataSourcePlugin, PluginInfo, HealthCheckResult, ConnectionInfo
from core.plugin_types import AssetType, DataType, PluginType
from plugins.plugin_interface import PluginLifecycle  # 添加PluginLifecycle导入
from plugins.http_response_cap import response_json_capped
from core.cache_freshness import is_fresh_dt


class YahooFinanceDataSourcePlugin(IDataSourcePlugin):
    """Yahoo Finance数据源插件"""

    def __init__(self):
        self.plugin_id = "examples.yahoo_finance_datasource"  # 添加plugin_id属性

        # 必须显式初始化这些属性（IDataSourcePlugin是抽象基类，不提供默认实现）
        self.initialized = False
        self.last_error = None
        self.plugin_state = PluginLifecycle.CREATED  # 初始状态（插件对象已创建）

        # 默认配置
        default_config = {
            'api_timeout': 30,
            'retry_count': 3,
            'cache_enabled': True,
            'cache_duration': 300,  # 5分钟
            'rate_limit': 100
        }

        self.config = default_config.copy()
        self._config = default_config.copy()
        self.session = None
        self.base_url = "https://query1.finance.yahoo.com"
        self.request_count = 0

        # 初始化缓存
        self._cache = {}
        self._cache_timestamps = {}

        # 插件类型标识（确保被识别为数据源插件）
        self.plugin_type = PluginType.DATA_SOURCE_STOCK
        self.connection_time = None
        self.last_activity = None
        self.last_error = None
        self.config = default_config.copy()
        self._enabled = True
        self.has_real_data = False
        self._context = None
        self._connected_ok = False
        self._cleanup_terminal = False

    def get_plugin_info(self) -> PluginInfo:
        return PluginInfo(
            id="datasource.yahoo_finance",
            name="Yahoo Finance数据源",
            version="1.0.0",
            description="从Yahoo Finance获取股票数据（历史/实时）",
            author="FactorWeave 团队",
            supported_asset_types=[AssetType.STOCK_A],
            supported_data_types=[DataType.HISTORICAL_KLINE, DataType.REAL_TIME_QUOTE],
            capabilities={
                "markets": ["US", "global"],
                "exchanges": ["NYSE", "NASDAQ", "AMEX"],
                "frequencies": ["1m", "2m", "5m", "15m", "30m", "60m", "90m", "1h", "1d", "5d", "1wk", "1mo", "3mo"],
                "real_time_support": True,
                "historical_data": True,
                "international_markets": True
            }
        )

    _CONFIG_KEYS = frozenset({
        'enabled', 'api_timeout', 'timeout', 'retry_count', 'max_retries',
        'cache_enabled', 'cache_duration', 'rate_limit', 'priority', 'weight'})

    def initialize(self, config: Dict[str, Any] = None) -> bool:
        """初始化:未知键拒绝,enabled strict且false返False不复活,
        数值域校验,全部校验通过才应用(失败不半应用)。"""
        try:
            if config is None:
                config = {}
            if not isinstance(config, dict):
                self.last_error = f"config_type_invalid:{type(config).__name__}"
                return False
            _unknown = sorted(str(k) for k in config if k not in self._CONFIG_KEYS)
            if _unknown:
                self.last_error = f"config_unknown_keys:{_unknown}"
                logger.error(f"Yahoo插件初始化失败: 未知配置键 {_unknown}")
                return False
            from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
            # cleanup 终态拒绝无参复活(安全默认,口径待主人确认):
            # 须显式 enabled=True 才可重新初始化。
            if getattr(self, '_cleanup_terminal', False) and not (
                    'enabled' in config and _ivb(config['enabled'])
                    and _sb(config['enabled'], default=False)):
                self.last_error = "cleanup_terminal_no_revive"
                self.initialized = False
                logger.warning("Yahoo插件已cleanup终态,无显式enabled=True不复活")
                return False
            if 'enabled' in config:
                if not _ivb(config['enabled']):
                    self.last_error = "config_enabled_invalid"
                    return False
                _enabled = _sb(config['enabled'], default=False)
            elif getattr(self, '_enabled', True) is False:
                self.last_error = "config_disabled"
                self.initialized = False
                logger.warning("Yahoo插件已显式禁用,无参重初始化不复活")
                return False
            else:
                _enabled = True
            if not _enabled:
                self._enabled = False
                self.initialized = False
                self.last_error = "config_disabled"
                if getattr(self, 'session', None):
                    try: self.session.close()
                    except Exception: pass
                    self.session = None
                logger.warning("Yahoo插件配置enabled=false,不初始化")
                return False
            import math as _m
            merged = dict(getattr(self, '_config', {}) or {})
            for _k, _v in config.items():
                if _k == 'enabled':
                    continue
                merged['api_timeout' if _k == 'timeout' else
                       'retry_count' if _k == 'max_retries' else _k] = _v
            def _num(key, lo, hi, integer=False):
                _v = merged.get(key)
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                        or not _m.isfinite(float(_v)) or not (lo < float(_v) <= hi) \
                        or (integer and int(_v) != _v):
                    return None
                return int(_v) if integer else float(_v)
            _timeout = _num('api_timeout', 0, 300)
            _retry = _num('retry_count', -1, 10, integer=True)
            _cache_dur = _num('cache_duration', 0, 86400)
            _rate = _num('rate_limit', 0, 100000)
            if _timeout is None or _retry is None or _cache_dur is None or _rate is None:
                self.last_error = "config_numeric_invalid"
                logger.error("Yahoo插件初始化失败: api_timeout/retry_count/cache_duration/rate_limit域外")
                return False
            if not _ivb(merged.get('cache_enabled', True)):
                self.last_error = "config_cache_enabled_invalid"
                return False
            for _k in ('priority', 'weight'):
                if _k in merged and (isinstance(merged[_k], bool)
                        or not isinstance(merged[_k], (int, float))
                        or not _m.isfinite(float(merged[_k]))):
                    self.last_error = f"config_{_k}_invalid"
                    return False
            merged.update(api_timeout=_timeout, retry_count=_retry,
                          cache_duration=_cache_dur, rate_limit=_rate,
                          cache_enabled=_sb(merged.get('cache_enabled', True)))
            import requests
            _session = requests.Session()
            _session.headers.update({
                "User-Agent": "FactorWeave-Quant-YahooFinance/1.0",
                "Accept": "application/json"})
            # 全部成功才应用
            if getattr(self, 'session', None):
                try: self.session.close()
                except Exception: pass
            self.session = _session
            self.config = merged
            self._config = merged.copy()
            self._enabled = True
            self.initialized = True
            self._cleanup_terminal = False
            self.last_error = None
            return True
        except Exception as e:
            logger.info(f"Yahoo Finance数据源插件初始化失败: {e}")
            self.last_error = str(e)
            return False

    def cleanup(self) -> None:
        """清理插件资源: 终态清健康防假连接 (迭代112)"""
        self.shutdown()

    def shutdown(self) -> None:
        """关闭插件，释放资源（新接口要求）"""
        try:
            if self.session:
                self.session.close()
        except Exception:
            pass
        self.session = None; self.initialized = False
        self._cleanup_terminal = True
        self._connected_ok = False; self._probe_ok_at = None
        self.connection_time = None
        try: self._cache.clear()
        except Exception: pass


    def _require_init(self):
        if not getattr(self, 'initialized', False):
            raise RuntimeError('Yahoo插件未初始化/已关停,拒绝数据路径复活')

    @staticmethod
    def _payload_ok(response) -> bool:
        """HTTP200不等于可用:同意页HTML/空result/error payload均判不可用。
        响应体流式封顶10MiB,超限判不可用。"""
        try:
            body = response_json_capped(response)
        except Exception:
            return False
        return YahooFinanceDataSourcePlugin._payload_body_ok(body)

    @staticmethod
    def _payload_body_ok(body) -> bool:
        fin = body.get('finance') if isinstance(body, dict) else None
        if not isinstance(fin, dict) or fin.get('error'):
            return False
        result = fin.get('result')
        if not isinstance(result,(list,tuple)) or not result:
            return False
        # trending payload须含真实quote身份+有限正价,空dict/同意页不算健康
        import math as _m
        for _item in result:
            _quotes=_item.get('quotes') if isinstance(_item,dict) else None
            if isinstance(_quotes,(list,tuple)):
                for _q in _quotes:
                    if isinstance(_q,dict) and _q.get('symbol'):
                        _p=_q.get('regularMarketPrice')
                        if isinstance(_p,(int,float)) and not isinstance(_p,bool) and _m.isfinite(float(_p)) and _p>0:
                            return True
            if isinstance(_item,dict) and _item.get('symbol'):
                _p=_item.get('regularMarketPrice')
                if isinstance(_p,(int,float)) and not isinstance(_p,bool) and _m.isfinite(float(_p)) and _p>0:
                    return True
        return False

    def health_check(self) -> HealthCheckResult:
        """健康检查"""
        if not getattr(self,'initialized',False):
            return HealthCheckResult(is_healthy=False, message="插件未初始化/已关闭", response_time=None)
        try:
            # 轻量探测：获取服务器时间或简单行情
            url = f"{self.base_url}/v1/finance/trending/US"
            import time as _time
            _t0 = _time.perf_counter()
            response = requests.get(url, timeout=self.config.get('api_timeout', 30), stream=True, allow_redirects=False)
            if response.status_code != 200:
                response.close()
            _ms = (_time.perf_counter() - _t0) * 1000
            if response.status_code == 200 and self._payload_ok(response):
                return HealthCheckResult(is_healthy=True, message="API访问正常", response_time=_ms, status_code=200)
            elif response.status_code == 200:
                return HealthCheckResult(is_healthy=False, message="API返回200但payload为空/错误(同意页或限流)", response_time=_ms, status_code=200)
            else:
                return HealthCheckResult(is_healthy=False, message=f"API不可用: HTTP {response.status_code}", response_time=_ms, status_code=response.status_code)
        except Exception as e:
            return HealthCheckResult(is_healthy=False, message=f"网络异常: {e}", response_time=None)

    def get_supported_asset_types(self) -> List[AssetType]:
        return [AssetType.STOCK_A]

    def get_supported_data_types(self) -> List[DataType]:
        return [DataType.HISTORICAL_KLINE, DataType.REAL_TIME_QUOTE]

    def get_data_source_name(self) -> str:
        """获取数据源名称（兼容旧接口）"""
        return "Yahoo Finance"

    # 兼容旧接口的方法保留（不在新路由中直接使用）
    def get_supported_data_types_legacy(self) -> List[str]:
        return ["stock_daily", "stock_intraday", "stock_info", "market_summary"]

    def fetch_data(self, symbol: str, data_type: str,
                   start_date: Optional[datetime] = None,
                   end_date: Optional[datetime] = None,
                   **params) -> pd.DataFrame:
        """
        获取数据

        Args:
            symbol: 股票代码
            data_type: 数据类型
            **params: 其他参数

        Returns:
            股票数据DataFrame
        """
        try:
            self._require_init()
            # 检查缓存
            cache_key = f"{symbol}_{data_type}_{start_date}_{end_date}_{str(params)}"  # 日期须入键防串缓存
            if self._config['cache_enabled'] and cache_key in self._cache:
                cache_time, cached_data = self._cache[cache_key]
                if is_fresh_dt(cache_time, self._config['cache_duration']):
                    return cached_data.copy() if hasattr(cached_data, 'copy') else __import__('copy').deepcopy(cached_data)
                self._cache.pop(cache_key, None)

            # 位置区间必须转发, 不得静默忽略
            _p = dict(params)
            if start_date is not None: _p.setdefault('start_date', start_date)
            if end_date is not None: _p.setdefault('end_date', end_date)
            if data_type in ("stock_daily", DataType.HISTORICAL_KLINE.value):
                data = self._fetch_daily_data(symbol, **_p)
            elif data_type == "stock_intraday":
                data = self._fetch_intraday_data(symbol, **_p)
            elif data_type == "stock_info":
                data = self._fetch_stock_info(symbol, **params)
            elif data_type == "market_summary":
                data = self._fetch_market_summary(**params)
            else:
                raise ValueError(f"不支持的数据类型: {data_type}")

            # 空结果不入缓存毒化, 不报成功
            _empty = data is None or (hasattr(data, 'empty') and data.empty)
            if _empty:
                if not self.last_error:
                    self.last_error = f"Yahoo无数据: {symbol} ({data_type})"
                _df = pd.DataFrame()
                _df.attrs.update({'error': self.last_error, 'degraded': True,
                                  'partial': True, 'status': 'empty',
                                  'empty_result': True})
                return _df
            _at = getattr(data, 'attrs', {}) or {}
            from core.bool_parsing import strict_bool as _sb_yh
            _is_degraded = bool(_sb_yh(_at.get('partial'))
                                or _sb_yh(_at.get('degraded'))
                                or _at.get('error')
                                or str(_at.get('status', '')).lower()
                                in ('degraded', 'partial', 'stale', 'empty',
                                    'error', 'failed'))
            if _is_degraded:
                # degraded 外层契约:保留 last_error 并在 attrs 明示,
                # 不清 error 冒充完整成功(口径待主人确认)
                data.attrs['degraded'] = True
                if not self.last_error:
                    self.last_error = str(_at.get('error') or 'Yahoo数据降级')
            if self._config['cache_enabled'] and not _is_degraded:
                # 有界缓存:扫过期+条目上限,过期幽灵不永久留存
                _now = datetime.now()
                for _k in [k for k, (t, _v) in list(self._cache.items())
                           if not is_fresh_dt(t, self._config['cache_duration'])]:
                    self._cache.pop(_k, None)
                self._cache[cache_key] = (_now, data.copy())
                while len(self._cache) > 256:
                    self._cache.pop(next(iter(self._cache)), None)
            if not _is_degraded:
                self.last_error = None
            return data

        except Exception as e:
            self.last_error = str(e)
            raise

    def get_real_time_data(self, symbols: List[str]) -> Dict[str, Any]:
        """简单的实时数据实现（返回最近收盘价模拟）"""
        try:
            self._require_init()
            result: Dict[str, Any] = {}
            for sym in symbols:
              try:
                df = self._fetch_daily_data(sym)
                if df is None or df.empty:
                    result[sym] = {'symbol': sym, 'price': None, 'stale': True,
                                   'error': self.last_error or '无数据'}
                    continue
                last = df.iloc[-1]
                import math as _m38
                _vals={}
                for _k in ('close','open','high','low','volume'):
                    _v=last.get(_k) if hasattr(last,'get') else None
                    if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _m38.isfinite(float(_v)) or (_k!='volume' and _v<=0) or (_k=='volume' and _v<0):
                        raise ValueError(f'Yahoo实时价字段{_k}非法:{_v!r}')
                    _vals[_k]=float(_v)
                _bar_ts = df.index[-1]
                try:
                    _bt=pd.to_datetime(_bar_ts)
                    from core.future_gate import moment_is_future as _mif221
                    if pd.isna(_bt) or _mif221(_bt):
                        raise ValueError('Yahoo bar未来日期')
                except ValueError: raise
                except Exception: pass
                try:
                    _bar_iso = _bar_ts.isoformat()
                    _age_days = (datetime.now() - _bar_ts.to_pydatetime().replace(tzinfo=None)).days
                except Exception:
                    _bar_iso, _age_days = str(_bar_ts), None
                result[sym] = {
                    'symbol': sym,
                    'price': float(last['close']),
                    'open': float(last['open']),
                    'high': float(last['high']),
                    'low': float(last['low']),
                    'volume': float(last['volume']),
                    # 日线收盘冒充实时: 时间戳用 bar 日期并披露陈旧
                    'timestamp': _bar_iso,
                    'bar_date': _bar_iso,
                    'fetched_at': datetime.now().isoformat(),
                    'data_age_days': _age_days,
                    'stale': True,
                    'delayed': True,
                }
              except Exception as _e:
                result[sym] = {'symbol': sym, 'price': None, 'stale': True, 'error': str(_e)}
            return result
        except Exception as e:
            self.last_error = str(e)
            # 空结果契约:失败逐标的披露,不以 {} 冒充无标的/成功
            try:
                return {sym: {'symbol': sym, 'price': None, 'stale': True,
                              'degraded': True, 'error': str(e)}
                        for sym in (symbols or [])}
            except Exception:
                return {'_error': {'symbol': None, 'price': None,
                                   'stale': True, 'degraded': True,
                                   'error': str(e)}}

    def _fetch_daily_data(self, symbol: str, **params) -> pd.DataFrame:
        try:
            import yfinance as yf
            ticker = yf.Ticker(symbol)
            hist_params = {'interval': params.get('interval', '1d')}
            start_date = params.get('start_date'); end_date = params.get('end_date')
            if start_date or end_date:
                if start_date: hist_params['start'] = start_date
                if end_date: hist_params['end'] = end_date
            else:
                hist_params['period'] = params.get('period', '1y')
            df = ticker.history(**hist_params)
            if df.empty:
                self.has_real_data = False
                self.last_error = 'Yahoo返回空数据'
                logger.warning(f"Yahoo Finance: 获取 {symbol} 日线数据为空")
                return pd.DataFrame()
            columns_map = {
                'Open': 'open', 'High': 'high', 'Low': 'low',
                'Close': 'close', 'Volume': 'volume'
            }
            df = df.rename(columns=columns_map)
            df = df[['open', 'high', 'low', 'close', 'volume']]
            self.has_real_data = True
            return df
        except Exception as e:
            self.has_real_data = False
            self.last_error = str(e)
            logger.warning(f"Yahoo Finance: 获取 {symbol} 日线数据失败: {e}")
            return pd.DataFrame()

    def _fetch_intraday_data(self, symbol: str, **params) -> pd.DataFrame:
        try:
            import yfinance as yf
            interval = params.get('interval', '1m')
            ticker = yf.Ticker(symbol)
            hist_params = {'interval': interval}
            start_date = params.get('start_date'); end_date = params.get('end_date')
            if start_date or end_date:
                if start_date: hist_params['start'] = start_date
                if end_date: hist_params['end'] = end_date
            else:
                hist_params['period'] = params.get('period', '5d')
            df = ticker.history(**hist_params)
            if df.empty:
                self.has_real_data = False
                self.last_error = 'Yahoo返回空数据'
                logger.warning(f"Yahoo Finance: 获取 {symbol} 分钟线数据为空")
                return pd.DataFrame()
            columns_map = {
                'Open': 'open', 'High': 'high', 'Low': 'low',
                'Close': 'close', 'Volume': 'volume'
            }
            df = df.rename(columns=columns_map)
            df = df[['open', 'high', 'low', 'close', 'volume']]
            self.has_real_data = True
            return df
        except Exception as e:
            self.has_real_data = False
            self.last_error = str(e)
            logger.warning(f"Yahoo Finance: 获取 {symbol} 分钟线数据失败: {e}")
            return pd.DataFrame()

    def _fetch_stock_info(self, symbol: str, **params) -> pd.DataFrame:
        try:
            import yfinance as yf
            ticker = yf.Ticker(symbol)
            info = ticker.info
            if not info:
                self.has_real_data = False
                self.last_error = 'Yahoo返回空数据'
                logger.warning(f"Yahoo Finance: 获取 {symbol} 股票信息为空")
                return pd.DataFrame()
            data = pd.DataFrame([{
                'symbol': symbol,
                'name': info.get('shortName', info.get('longName', symbol)),
                'sector': info.get('sector', ''),
                'market_cap': info.get('marketCap'),
                'pe_ratio': info.get('trailingPE'),
                'dividend_yield': info.get('dividendYield')
            }])
            data.set_index('symbol', inplace=True)
            self.has_real_data = True
            return data
        except Exception as e:
            self.has_real_data = False
            self.last_error = str(e)
            logger.warning(f"Yahoo Finance: 获取 {symbol} 股票信息失败: {e}")
            return pd.DataFrame()

    def _fetch_market_summary(self, **params) -> pd.DataFrame:
        try:
            import yfinance as yf
            indices = ['SPY', 'QQQ', 'IWM', 'DIA']
            summary_data = []
            failed = []
            for symbol in indices:
                try:
                    ticker = yf.Ticker(symbol)
                    info = ticker.info
                    if not info:
                        failed.append(symbol)  # 空info不整行填0冒充行情
                        continue
                    summary_data.append({
                        'symbol': symbol,
                        'name': info.get('shortName', info.get('longName', symbol)),
                        'price': info.get('regularMarketPrice'),
                        'change': info.get('regularMarketChange'),
                        'change_percent': info.get('regularMarketChangePercent'),
                        'volume': info.get('regularMarketVolume'),
                        'market_cap': info.get('marketCap')
                    })
                except Exception as e:
                    failed.append(symbol)
                    logger.warning(f"Yahoo Finance: 获取 {symbol} 市场摘要失败: {e}")
            if not summary_data:
                self.has_real_data = False
                self.last_error = f"Yahoo市场摘要全失败: {failed}"
                _df = pd.DataFrame(); _df.attrs['error'] = self.last_error
                return _df
            data = pd.DataFrame(summary_data)
            data.set_index('symbol', inplace=True)
            if failed:
                data.attrs['partial'] = True
                data.attrs['failed_symbols'] = failed
            self.has_real_data = True
            return data
        except Exception as e:
            self.has_real_data = False
            self.last_error = str(e)
            logger.warning(f"Yahoo Finance: 获取市场摘要失败: {e}")
            return pd.DataFrame()

    def get_config_schema(self) -> Dict[str, Any]:
        """获取配置模式"""
        return {
            'type': 'object',
            'properties': {
                'api_timeout': {
                    'type': 'integer',
                    'minimum': 5,
                    'maximum': 120,
                    'default': 30,
                    'title': 'API超时时间(秒)'
                },
                'retry_count': {
                    'type': 'integer',
                    'minimum': 0,
                    'maximum': 10,
                    'default': 3,
                    'title': '重试次数'
                },
                'cache_enabled': {
                    'type': 'boolean',
                    'default': True,
                    'title': '启用缓存'
                },
                'cache_duration': {
                    'type': 'integer',
                    'minimum': 60,
                    'maximum': 3600,
                    'default': 300,
                    'title': '缓存时长(秒)'
                }
            },
            'required': ['api_timeout', 'retry_count']
        }

    def get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        import copy as _c; return _c.deepcopy(self._config)

    def validate_config(self, config: Dict[str, Any]) -> bool:
        """验证配置"""
        try:
            timeout = config.get('api_timeout', 30)
            retry_count = config.get('retry_count', 3)

            if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 5 or timeout > 120:
                return False

            if isinstance(retry_count, bool) or not isinstance(retry_count, int) or retry_count < 0 or retry_count > 10:
                return False

            return True

        except Exception:
            return False

    def on_event(self, event_name: str, *args, **kwargs) -> None:
        """处理事件"""
        if event_name == "market_close" and self._context:
            # 市场收盘时清理缓存
            self._cache.clear()
            self._context.logger.info("Yahoo Finance数据源：市场收盘，清理缓存")

    def _on_market_close(self) -> None:
        """市场收盘事件处理器"""
        if self._context:
            self._context.logger.debug("Yahoo Finance数据源：处理市场收盘事件")

    def test_connection(self) -> Dict[str, Any]:
        """
        测试连接

        Returns:
            测试结果
        """
        try:
            # 尝试获取测试数据
            test_data = self.fetch_data("AAPL", "stock_daily")

            _n = len(test_data) if test_data is not None else 0
            return {'success': _n > 0,
                    'message': '连接成功' if _n > 0 else f'连接无数据: {self.last_error}',
                    'data_points': _n}

        except Exception as e:
            return {
                'success': False,
                'message': f'连接失败: {e}',
                'data_points': 0
            }

    def get_available_symbols(self, **params) -> List[str]:
        market = params.get('market', 'US')
        try:
            assets = self.get_asset_list(AssetType.STOCK_A, market)
            symbols = [item['symbol'] for item in assets if item.get('symbol')]
            if not symbols:
                logger.warning(f"Yahoo Finance: 获取可用股票列表为空, market={market}")
            return symbols
        except Exception as e:
            logger.warning(f"Yahoo Finance: 获取可用股票列表失败: {e}")
            self.last_error = str(e)
            return []

    def create_config_widget(self, parent: Optional[QWidget] = None) -> QWidget:
        """创建配置组件"""
        widget = QWidget(parent)
        layout = QVBoxLayout(widget)

        # 基本配置
        config_form = QFormLayout()

        # API超时
        timeout_edit = QLineEdit(str(self._config['api_timeout']))
        config_form.addRow("API超时(秒):", timeout_edit)

        # 重试次数
        retry_edit = QLineEdit(str(self._config['retry_count']))
        config_form.addRow("重试次数:", retry_edit)

        layout.addLayout(config_form)

        # 测试连接按钮
        test_btn = QPushButton("测试连接")
        layout.addWidget(test_btn)

        # 测试结果显示
        result_text = QTextEdit()
        result_text.setMaximumHeight(100)
        result_text.setReadOnly(True)
        layout.addWidget(result_text)

        def test_connection():
            """测试连接"""
            result = self.test_connection()
            if result['success']:
                result_text.setPlainText(f" {result['message']}")
                result_text.setStyleSheet("color: green;")
            else:
                result_text.setPlainText(f" {result['message']}")
                result_text.setStyleSheet("color: red;")

        def save_config():
            """保存配置"""
            try:
                self._config['api_timeout'] = int(timeout_edit.text())
                self._config['retry_count'] = int(retry_edit.text())

                if self._context:
                    self._context.save_plugin_config(
                        self.metadata.name, self._config)

            except ValueError:
                result_text.setPlainText("配置格式错误")
                result_text.setStyleSheet("color: red;")

        test_btn.clicked.connect(test_connection)
        timeout_edit.textChanged.connect(save_config)
        retry_edit.textChanged.connect(save_config)

        return widget

    @property
    def plugin_info(self) -> PluginInfo:
        """获取插件信息"""
        return PluginInfo(
            id=f"{self.__class__.__name__.lower()}",
            name=getattr(self, 'name', self.__class__.__name__),
            version=getattr(self, 'version', '1.0.0'),
            description=getattr(self, 'description', '数据源插件'),
            author=getattr(self, 'author', 'FactorWeave-Quant Team'),
            supported_asset_types=getattr(self, 'supported_asset_types', [AssetType.STOCK_A]),
            supported_data_types=getattr(self, 'supported_data_types', [DataType.HISTORICAL_KLINE]),
            capabilities={
                "markets": ["SH", "SZ"],
                "frequencies": ["1m", "5m", "15m", "30m", "60m", "D"],
                "real_time_support": True,
                "historical_data": True
            }
        )

    def connect(self, **kwargs) -> bool:
        """连接数据源"""
        try:
            import requests
            test_url = f"{self.base_url}/v1/finance/trending/US"
            response = self.session.get(test_url, timeout=self.config.get('api_timeout', 30), stream=True, allow_redirects=False)
            if response.status_code != 200:
                response.close()
            # R248: 原实现将 403(地域封锁)/429(限流)/451 误判为成功，
            # 选中此类数据源后所有数据请求必失败（R247"验证过浅"教训的 HTTP 变体）
            if response.status_code == 200 and self._payload_ok(response):
                self.connection_time = datetime.now()
                self.last_activity = datetime.now()
                self._probe_ok_at = self.last_activity
                self._connected_ok = True
                logger.info(f"{self.__class__.__name__} 连接成功")
                return True
            else:
                self._connected_ok = False; self._probe_ok_at = None; self.connection_time = None
                logger.warning(f"{self.__class__.__name__} 连接失败: HTTP {response.status_code}")
                return False
        except Exception as e:
            self._connected_ok = False; self._probe_ok_at = None; self.connection_time = None
            logger.error(f"连接失败: {e}")
            self.last_error = str(e)
            return False

    def disconnect(self) -> bool:
        """断开连接"""
        try:
            if self.session:
                self.session.close()
            self.connection_time = None
            self._connected_ok = False
            self.initialized = False
            self.session = None
            self._cache.clear()
            logger.info(f"{self.__class__.__name__} 断开连接")
            return True
        except Exception as e:
            logger.error(f"断开连接失败: {e}")
            return False

    def is_connected(self) -> bool:
        """检查连接状态: 以真实connect成功为准, initialized不算连接"""
        if not (getattr(self, '_connected_ok', False) and self.session and self.connection_time):
            return False
        from core.cache_freshness import is_fresh_dt as _ifd
        return _ifd(getattr(self, '_probe_ok_at', None), 300)

    def get_connection_info(self):
        """获取连接信息"""
        from core.data_source_extensions import ConnectionInfo
        return ConnectionInfo(
            is_connected=self.is_connected(),
            connection_time=self.connection_time,
            last_activity=self.last_activity,
            connection_params={
                "server_info": "localhost",
                "api_timeout": self.config.get('api_timeout', 30)
            },
            error_message=self.last_error
        )

    def get_asset_list(self, asset_type: AssetType, market: str = None) -> List[Dict[str, Any]]:
        """获取资产列表"""
        try:
            url = f"{self.base_url}/v1/finance/trending/{market or 'US'}"
            response = self.session.get(url, timeout=self.config.get('api_timeout', 30), stream=True, allow_redirects=False)
            # 单次封顶读取后复用body,不二次读流
            data = response_json_capped(response) if response.status_code == 200 else None
            if response.status_code != 200:
                response.close()
            if response.status_code == 200 and self._payload_body_ok(data):
                _quotes = (((data.get('finance') or {}).get('result') or [{}])[0].get('quotes')
                           if isinstance(data,dict) else None) or data.get('quotes', [])
                result = []
                for item in _quotes:
                    result.append({
                        'symbol': item.get('symbol'),
                        'name': item.get('shortName', item.get('longName', '')),
                        'type': 'stock',
                        'market': market or 'US'
                    })
                self.last_error = None
                return result
            self.last_error = f"Yahoo资产列表失败: HTTP {response.status_code}"
            return []
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"获取资产列表失败: {e}")
            return []

    def get_kdata(self, symbol: str, freq: str = "D", start_date: str = None,
                  end_date: str = None, count: int = None) -> pd.DataFrame:
        """获取K线数据"""
        try:
            self._require_init()
            if not isinstance(symbol, str) or not symbol.strip():
                raise ValueError('symbol须非空字符串')
            if count is not None and (isinstance(count,bool) or not isinstance(count,int) or not 1<=count<=100000):
                raise ValueError('count须1..100000整数')
            import yfinance as yf
            _FREQ = {'D':'1d','d':'1d','1D':'1d','W':'1wk','M':'1mo','60':'60m','1H':'60m','30':'30m','15':'15m','5':'5m','1':'1m'}
            if str(freq) not in _FREQ:
                raise ValueError(f'未知freq拒绝直通: {freq!r}')
            # 区间严格解析:垃圾日期/起>止拒绝,不直通上游静默改默认
            _start_ts = _end_ts = None
            for _lbl, _val in (('start_date', start_date), ('end_date', end_date)):
                if _val is not None:
                    _ts = pd.to_datetime(_val, errors='coerce')
                    if pd.isna(_ts):
                        raise ValueError(f'invalid_{_lbl}:{_val!r}')
                    if _lbl == 'start_date': _start_ts = _ts
                    else: _end_ts = _ts
            if _start_ts is not None and _end_ts is not None and _start_ts > _end_ts:
                raise ValueError('start_date>end_date')
            ticker = yf.Ticker(symbol)
            params = {'interval': _FREQ[str(freq)]}
            if start_date or end_date:
                if start_date: params['start'] = start_date
                if end_date: params['end'] = end_date
            else:
                params['period'] = '1y'
            df = ticker.history(**params)  # count不透传, 取数后tail
            if df is None or df.empty:
                self.last_error = f"Yahoo无K线数据: {symbol}"
                _df = pd.DataFrame(); _df.attrs['error'] = self.last_error; return _df
            df = df.reset_index().rename(columns={'index':'date','Date':'date','Datetime':'date','Open':'open','High':'high','Low':'low','Close':'close','Volume':'volume'})
            _cols = [c for c in ['date','open','high','low','close','volume'] if c in df.columns]
            df = df[_cols]
            if count is not None:
                df = df.tail(count).reset_index(drop=True)
            _num = [c for c in ('open','high','low','close') if c in df.columns]
            import math as _m2
            _bad = len(_num) < 4
            if not _bad:
                for _c in _num + (['volume'] if 'volume' in df.columns else []):
                    if df[_c].dtype == bool or (df[_c].dtype == object and df[_c].map(lambda v: isinstance(v,bool)).any()):
                        _bad = True; break
                    _v = pd.to_numeric(df[_c], errors='coerce')
                    if _v.isna().any() or not _v.map(_m2.isfinite).all() or (_v < 0).any() or (_c != 'volume' and (_v <= 0).any()):
                        _bad = True; break
            if not _bad:
                _o,_h,_l,_c=(pd.to_numeric(df[x],errors='coerce') for x in ('open','high','low','close'))
                if not ((_h>=_l)&(_h>=_o)&(_h>=_c)&(_l<=_o)&(_l<=_c)).all():
                    _bad = True
            if not _bad:
                for _ic in ('symbol','code','ticker'):
                    if _ic in df.columns and any(str(v).strip().upper() != symbol.strip().upper() for v in df[_ic]):
                        _bad = True
            if 'date' not in df.columns:
                _bad = True
            if not _bad and 'date' in df.columns:
                _dts = pd.to_datetime(df['date'], errors='coerce')
                from core.future_gate import axis_has_future as _ahf221
                if _dts.isna().any() or _dts.duplicated().any() or not _dts.is_monotonic_increasing or _ahf221(_dts, date_only=True):
                    _bad = True
                # 请求区间外行拒绝交付(上游串区间不冒充)
                _dnaive = _dts.dt.tz_localize(None) if getattr(_dts.dtype,'tz',None) is not None else _dts
                if _start_ts is not None and (_dnaive < _start_ts.tz_localize(None) if getattr(_start_ts,'tzinfo',None) else _dnaive < _start_ts).any():
                    _bad = True
                if _end_ts is not None and (_dnaive > (_end_ts.tz_localize(None) if getattr(_end_ts,'tzinfo',None) else _end_ts) + pd.Timedelta(days=1)).any():
                    _bad = True
            if _bad:
                self.last_error = f"Yahoo K线缺列/坏值/日期非法拒绝交付: {symbol}"
                _df = pd.DataFrame(); _df.attrs['error'] = self.last_error; return _df
            self.last_error = None
            return df
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"获取K线数据失败: {e}")
            _df = pd.DataFrame(); _df.attrs['error'] = str(e); return _df

    def get_real_time_quotes(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """获取实时行情"""
        try:
            self._require_init()
            if isinstance(symbols, (str, bytes)) or not isinstance(symbols, (list, tuple)) or not symbols:
                raise TypeError('symbols须非空列表')
            import yfinance as yf
            _invalid = [s for s in symbols if not isinstance(s, str) or not s.strip()]
            _raw = [s.strip() for s in symbols if isinstance(s, str) and s.strip()]
            symbols = list(dict.fromkeys(_raw))
            if not symbols:
                raise TypeError('symbols无有效代码')
            _truncated = len(symbols) > 500 or bool(_invalid)
            symbols = symbols[:500]
            if _truncated:
                self.last_error = 'Yahoo实时报价超500截断,partial'
            result = []
            tickers = yf.Tickers(' '.join(symbols))
            for symbol in symbols:
                try:
                    ticker = tickers.tickers.get(symbol)
                    if not ticker:
                        result.append({'symbol': symbol, 'price': None, 'stale': True, 'partial': True, 'error': 'Yahoo缺失ticker'})
                    if ticker:
                        info = ticker.info
                        if not isinstance(info, dict):
                            raise ValueError('Yahoo info非dict')
                        _info_sym = info.get('symbol')
                        if _info_sym is not None and str(_info_sym).strip().upper() != symbol.upper():
                            raise ValueError(f'Yahoo身份冲突:{_info_sym!r}!={symbol!r}')
                        _price = info.get('currentPrice') or info.get('regularMarketPrice')
                        import math as _m
                        if not (isinstance(_price,(int,float)) and not isinstance(_price,bool) and _m.isfinite(_price) and _price>0):
                            _price = None  # NaN/Inf/非正不冒充现价 (迭代112)
                        def _fin(_v):
                            return float(_v) if isinstance(_v,(int,float)) and not isinstance(_v,bool) and _m.isfinite(_v) else None
                        _ts = info.get('regularMarketTime')
                        _age = None
                        if isinstance(_ts,(int,float)) and not isinstance(_ts,bool) and _m.isfinite(_ts):
                            _age = datetime.now().timestamp() - float(_ts)
                        _stale = (not _price) or _age is None or _age < -300 or _age > 900
                        result.append({
                            'symbol': symbol,
                            'price': float(_price) if _price else None,
                            'change': _fin(info.get('regularMarketChange')),
                            'change_pct': _fin(info.get('regularMarketChangePercent')),
                            'volume': _fin(info.get('volume')),
                            'timestamp': _ts if _age is not None else None,
                            'received_at': datetime.now(),
                            'stale_unknown': _age is None,
                            'stale': _stale,
                            'partial': _truncated,
                            'error': None if (_price and not _stale) else ('Yahoo报价陈旧/时间未知' if _price else 'Yahoo无现价'),
                        })
                except Exception as e:
                    self.last_error = str(e)
                    result.append({'symbol': symbol, 'price': None, 'stale': True, 'error': str(e)})
                    logger.warning(f"获取{symbol}行情失败: {e}")
            if _invalid:
                for _bad_sym in _invalid:
                    result.append({'symbol': repr(_bad_sym), 'price': None,
                                   'stale': True, 'partial': True, 'degraded': True,
                                   'error': 'invalid_symbol'})
            return result
        except Exception as e:
            logger.error(f"获取实时行情失败: {e}")
            self.last_error = str(e)
            _syms = symbols if isinstance(symbols, (list, tuple)) and symbols else [None]
            return [{'symbol': s, 'price': None, 'stale': True,
                     'partial': True, 'degraded': True, 'error': str(e)}
                    for s in _syms]
