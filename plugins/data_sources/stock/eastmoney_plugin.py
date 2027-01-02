from loguru import logger
"""
东方财富股票数据源插件

提供东方财富数据源的股票数据获取功能，支持：
- A股股票基本信息
- 历史K线数据
- 实时行情数据
- 财务数据
- 资金流向数据

使用东方财富API作为数据源：
- 高频实时数据
- 丰富的技术指标
- 资金流向分析

作者: FactorWeave-Quant 开发团队
版本: 1.0.0
日期: 2024
"""

import time
import json
import requests
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any
import numpy as np
import pandas as pd
def _empty_marked(reason="empty"):
    _d=pd.DataFrame(); _d.attrs["error"]=reason; _d.attrs["degraded"]=True; return _d

from core.data_source_extensions import IDataSourcePlugin, PluginInfo, HealthCheckResult
from core.data_source_data_models import QueryParams
from core.plugin_types import PluginType, AssetType, DataType
from core.network.universal_network_config import INetworkConfigurable, NetworkEndpoint, PluginNetworkConfig
from plugins.plugin_interface import PluginLifecycle
from core.cache_freshness import is_fresh_dt

from plugins.http_response_cap import response_json_capped
logger = logger.bind(module=__name__)

def _validate_eastmoney_url(url, *, base=False):
    """东财端点校验:仅 https + *.eastmoney.com 白名单后缀。

    复用仓内 SSRF helper 做 scheme/userinfo/本地名/IP 字面量拦截;
    dns_resolve=False 避免离线/fake-IP 代理下合法东财域名被 DNS 误杀,
    主机白名单本身已排除内网/元数据目标。返回规范化 URL,非法抛 ValueError。
    """
    from urllib.parse import urlparse
    if not isinstance(url, str) or not url.strip() or url != url.strip():
        raise ValueError(f"eastmoney endpoint invalid: {url!r}")
    from core.security.url_validator import validate_url as _vu
    _ok, _reason = _vu(url, dns_resolve=False, mode="strict")
    if not _ok:
        raise ValueError(f"eastmoney endpoint rejected: {_reason}")
    _p = urlparse(url)
    _host = (_p.hostname or '').lower().rstrip('.')
    if _p.scheme.lower() != 'https':
        raise ValueError("eastmoney endpoint must be https")
    if _host != 'eastmoney.com' and not _host.endswith('.eastmoney.com'):
        raise ValueError(f"eastmoney endpoint host not allowlisted: {_host}")
    try:
        _port = _p.port
    except ValueError:
        raise ValueError("eastmoney endpoint port invalid")
    if _port not in (None, 443):
        raise ValueError("eastmoney endpoint port must be 443")
    if base and (_p.query or _p.fragment):
        raise ValueError("eastmoney base_url must not carry query/fragment")
    return url.rstrip('/') if base else url


class _EastMoneySession(requests.Session):
    """请求级 SSRF 门:直改 config.base_url 或 3xx 跳内网都拦在发出前。"""

    def request(self, method, url, **kwargs):
        _validate_eastmoney_url(str(url))
        # 禁跟随重定向:凭据/签名头不得随3xx跨主机,3xx由调用方按失败处理
        kwargs.setdefault('allow_redirects', False)
        return super().request(method, url, **kwargs)

    def resolve_redirects(self, resp, req, **kwargs):
        from urllib.parse import urljoin
        for _r in super().resolve_redirects(resp, req, **kwargs):
            _loc = _r.headers.get('location') if _r.headers else None
            if _loc:
                _validate_eastmoney_url(urljoin(_r.url, _loc))
            yield _r


# 默认配置集中
DEFAULT_CONFIG = {
    'base_url': 'https://push2.eastmoney.com',
    'api_urls': {
        'stock_list': '/api/qt/clist/get',
        'kline': '/api/qt/stock/kline/get',
        'realtime': '/api/qt/ulist.np/get',
        'financial': '/api/qt/stock/financial/get'
    },
    'timeout': 30,
    'max_retries': 3
}


class EastMoneyStockPlugin(IDataSourcePlugin):
    """东方财富股票数据源插件（异步优化版）"""

    def __init__(self):
        # 调用父类初始化（IDataSourcePlugin是抽象基类，没有实际的__init__）
        super().__init__()

        self.logger = logger  # 添加logger属性

        # 必须显式初始化这些属性（IDataSourcePlugin是抽象基类，不提供默认实现）
        self.initialized = False
        self.last_error = None
        self.plugin_state = PluginLifecycle.CREATED  # 初始状态（插件对象已创建）

        self.config = __import__('copy').deepcopy(DEFAULT_CONFIG)
        self._probe_ok_at = None
        self.session = None
        self.request_count = 0
        self.timeout = int(self.config.get('timeout', DEFAULT_CONFIG['timeout']))

        # 插件基本信息
        self.plugin_id = "data_sources.eastmoney_plugin"  # 修正plugin_id属性
        self.name = "东方财富股票数据源插件"
        self.version = "1.0.0"
        self.description = "提供东方财富高频实时数据和技术分析数据"
        self.author = "FactorWeave-Quant 开发团队"

        # 插件类型标识
        self.plugin_type = PluginType.DATA_SOURCE_STOCK

        # 联网查询地址配置（endpointhost字段）
        self.endpointhost = [
            "https://datacenter-web.eastmoney.com/api/status",
            "https://push2.eastmoney.com/api/health",
            "https://quote.eastmoney.com/api/status"
        ]

        # 支持的市场
        self.supported_markets = {
            '1': '上海主板',
            '0': '深圳主板',
            '17': '创业板',
            '33': '科创板'
        }

    def connect(self, **kwargs) -> bool:
        """连接数据源"""
        try:
            if getattr(self, '_enabled', True) is False:
                self.last_error = "config_disabled"
                return False
            if not self.session:
                self.session = _EastMoneySession()
                self.session.headers.update({
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
                })

            # 测试连接(端点先校验,直改config也不能把探活带去内网)
            _validate_eastmoney_url(self.config.get('base_url'), base=True)
            test_url = f"{self.config['base_url']}/api/qt/clist/get"
            response = self.session.get(test_url, timeout=10, params={'pn': 1, 'pz': 1, 'po': 1, 'fid': 'f3'}, stream=True, allow_redirects=False)

            if response.status_code == 200:
                # 200 不等于可用: 校验 payload 真有 data
                try:
                    payload = response_json_capped(response)  # 流式封顶10MiB
                except Exception:
                    payload = None
                if not payload or not isinstance(payload.get('data'),dict) or not payload['data'].get('diff'):
                    self.logger.error("东方财富连接响应无数据 payload")
                    return False
                self.initialized = True
                from datetime import datetime as _dt; self._probe_ok_at=_dt.now(); self.last_activity=self._probe_ok_at
                self.logger.info("东方财富数据源连接成功")
                return True
            else:
                self.logger.error(f"东方财富连接失败，状态码: {response.status_code}")
                return False

        except Exception as e:
            self._probe_ok_at = None
            self.last_error = str(e)
            self.logger.error(f"东方财富连接失败: {e}")
            return False

    def disconnect(self) -> bool:
        """断开连接"""
        try:
            if self.session:
                self.session.close()
                self.session = None
            self.initialized = False
            self._probe_ok_at = None
            self.logger.info("东方财富数据源断开连接")
            return True
        except Exception as e:
            self.logger.error(f"东方财富断开连接失败: {e}")
            return False

    def is_connected(self) -> bool:
        """检查连接状态: 初始化/session不算连接, 须真实探活且新鲜(300s)"""
        if not (self.initialized and self.session is not None):
            return False
        return is_fresh_dt(getattr(self, '_probe_ok_at', None), 300)

    def get_connection_info(self):
        """获取连接信息"""
        from core.data_source_extensions import ConnectionInfo
        return ConnectionInfo(
            is_connected=self.is_connected(),
            connection_time=getattr(self, 'connection_time', None),
            last_activity=getattr(self, 'last_activity', None),
            connection_params={
                'base_url': self.config.get('base_url', DEFAULT_CONFIG['base_url']),
                'port': 443,
                'timeout': self.config.get('timeout', DEFAULT_CONFIG['timeout'])
            },
            error_message=getattr(self, 'last_error', None)
        )

    def get_supported_asset_types(self) -> List[AssetType]:
        """获取支持的资产类型"""
        return [AssetType.STOCK_A]

    _CONFIG_KEYS = frozenset({
        'enabled', 'base_url', 'api_urls', 'timeout', 'max_retries',
        'priority', 'weight'})

    def initialize(self, config: Dict[str, Any] = None) -> bool:
        """
        同步初始化插件（快速，不做网络连接）
        未知键拒绝,enabled strict_bool,无参重初始化不复活显式禁用。
        网络测试已移至 _do_connect() 方法，在后台线程中执行
        """
        try:
            if config is None:
                config = {}
            if not isinstance(config, dict):
                raise ValueError(f"config须dict/None: {type(config).__name__}")
            _unknown = sorted(str(k) for k in config if k not in self._CONFIG_KEYS)
            if _unknown:
                raise ValueError(f"config_unknown_keys:{_unknown}")
            from core.bool_parsing import strict_bool, is_valid_bool_value
            if 'enabled' in config:
                if not is_valid_bool_value(config['enabled']):
                    raise ValueError("config_enabled_invalid")
                _enabled = strict_bool(config['enabled'], default=False)
            elif getattr(self, '_enabled', True) is False:
                self.last_error = "config_disabled"
                self.initialized = False
                self.plugin_state = PluginLifecycle.DEACTIVATED
                logger.warning("东方财富插件已显式禁用,无参重初始化不复活")
                return False
            else:
                _enabled = True
            if not _enabled:
                self._enabled = False
                self.enabled = False
                self.initialized = False
                self.last_error = "config_disabled"
                self.plugin_state = PluginLifecycle.DEACTIVATED
                logger.warning("东方财富插件配置enabled=false,不初始化")
                return False
            self.plugin_state = PluginLifecycle.INITIALIZING

            # 合并配置:先校验转换,成功才原子赋值+换session(失败不半应用)
            merged = __import__('copy').deepcopy(DEFAULT_CONFIG)
            merged.update(config)
            def _pos_int(v, name, allow_zero=False):
                if isinstance(v, bool) or int(v) != v or int(v) < (0 if allow_zero else 1):
                    raise ValueError(f"{name}须为{'非负' if allow_zero else '正'}整数: {v!r}")
                return int(v)
            _timeout = _pos_int(merged.get('timeout', DEFAULT_CONFIG['timeout']), 'timeout')
            if _timeout > 300:
                raise ValueError("timeout须<=300")
            _max_retries = _pos_int(merged.get('max_retries', DEFAULT_CONFIG['max_retries']), 'max_retries', allow_zero=True)
            # 端点全校验后才应用:base_url 白名单 + api_urls 只能是站内路径,
            # 防 config 把请求带去内网/元数据(SSRF)或 //evil 主机相对跳转
            merged['base_url'] = _validate_eastmoney_url(
                merged.get('base_url'), base=True)
            _api = merged.get('api_urls')
            if not isinstance(_api, dict):
                raise ValueError("api_urls须dict")
            _api_merged = dict(DEFAULT_CONFIG['api_urls'])
            for _k, _v in _api.items():
                if _k not in DEFAULT_CONFIG['api_urls']:
                    raise ValueError(f"api_urls未知键: {_k}")
                if not isinstance(_v, str) or not _v.startswith('/') \
                        or _v.startswith('//') or '\\' in _v or '://' in _v:
                    raise ValueError(f"api_urls.{_k}须站内路径: {_v!r}")
                _api_merged[_k] = _v
            merged['api_urls'] = _api_merged
            for _k in ('priority', 'weight'):
                if _k in merged and (isinstance(merged[_k], bool)
                                     or not isinstance(merged[_k], (int, float))):
                    raise ValueError(f"{_k}须数值")
            _session = _EastMoneySession()
            _session.headers.update({
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Referer': 'https://quote.eastmoney.com/',
                'Accept': 'application/json, text/plain, */*'
            })
            _old_session = getattr(self, 'session', None)
            self.config = merged
            self.session = _session
            self.timeout = _timeout
            self.max_retries = _max_retries
            self._probe_ok_at = None  # 新配置/新session:旧探活不冒充新端点健康
            if _old_session is not None:
                try: _old_session.close()
                except Exception: pass

            # 标记初始化完成（不做网络测试）
            self._enabled = True
            self.enabled = True
            self.initialized = True
            self.plugin_state = PluginLifecycle.INITIALIZED
            logger.info("东方财富插件同步初始化完成（<100ms，网络连接将在后台进行）")
            return True

        except Exception as e:
            self.last_error = str(e)
            self.initialized = False
            self.plugin_state = PluginLifecycle.FAILED
            logger.error(f"东方财富股票数据源插件初始化失败: {e}")
            return False

    def _do_connect(self) -> bool:
        """
        实际连接逻辑（在后台线程中执行）
        将原来在 initialize() 中的网络测试移到这里
        """
        try:
            if getattr(self, '_enabled', True) is False:
                self.last_error = "config_disabled"
                return False
            logger.info("东方财富插件开始连接测试...")

            # 网络测试（原来在 initialize 中的代码）
            base_url = _validate_eastmoney_url(
                self.config.get('base_url', DEFAULT_CONFIG['base_url']), base=True)
            api = self.config.get('api_urls', DEFAULT_CONFIG['api_urls'])
            test_url = f"{base_url}{api['stock_list']}"
            params = {
                'pn': '1',
                'pz': '20',
                'po': '1',
                'np': '1',
                'fltt': '2',
                'invt': '2',
                'fid': 'f3',
                'fs': 'm:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81',  # +北交所段
                'fields': 'f12,f14,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11'
            }

            response = self.session.get(test_url, params=params, timeout=self.timeout, stream=True, allow_redirects=False)

            if response.status_code == 200:
                data = response_json_capped(response)  # 流式封顶10MiB
                if data and 'data' in data and data['data']:
                    logger.info("东方财富插件连接成功，网络正常")
                    self.plugin_state = PluginLifecycle.CONNECTED
                    from datetime import datetime as _dt
                    self._probe_ok_at = _dt.now()
                    self.last_activity = self._probe_ok_at
                    return True
                else:
                    logger.warning("东方财富测试数据异常, 不报连接成功")
                    self._probe_ok_at = None
                    self.plugin_state = PluginLifecycle.FAILED
                    self.last_error = "eastmoney probe payload empty"
                    return False
            else:
                raise Exception(f"API返回状态码: {response.status_code}")

        except Exception as e:
            self.last_error = str(e)
            self._probe_ok_at = None
            self.plugin_state = PluginLifecycle.FAILED
            logger.error(f"❌ 东方财富插件连接失败: {e}")
            return False

    def health_check(self) -> HealthCheckResult:
        """健康检查"""
        start_time = time.time()

        try:
            if not self.initialized or not self.session:
                return HealthCheckResult(
                    is_healthy=False,
                    response_time=None,
                    message="插件未初始化"
                )

            # 测试API连接
            base_url = _validate_eastmoney_url(
                self.config.get('base_url', DEFAULT_CONFIG['base_url']), base=True)
            api = self.config.get('api_urls', DEFAULT_CONFIG['api_urls'])
            test_url = f"{base_url}{api['stock_list']}"
            params = {'pn': '1', 'pz': '1', 'np': '1', 'fltt': '2', 'invt': '2'}

            response = self.session.get(test_url, params=params, timeout=10, stream=True, allow_redirects=False)
            response_time = (time.time() - start_time) * 1000

            if response.status_code == 200:
                data = response_json_capped(response)  # 流式封顶10MiB
                if data and isinstance(data.get('data'),dict) and data['data'].get('diff'):
                    from datetime import datetime as _dt
                    self._probe_ok_at = _dt.now()
                    self.last_activity = self._probe_ok_at
                    return HealthCheckResult(
                        is_healthy=True,
                        response_time=response_time,
                        message="ok"
                    )

            return HealthCheckResult(
                is_healthy=False,
                response_time=response_time,
                message="API返回数据异常"
            )

        except Exception as e:
            # 网络异常就是不健康 (旧实现 initialized 时恒报健康,
            # 死源永远留在 failover 候选首位吃超时)
            response_time = (time.time() - start_time) * 1000
            return HealthCheckResult(
                is_healthy=False,
                response_time=response_time,
                message=f"网络异常: {str(e)[:80]}"
            )

    def get_asset_list(self, asset_type, market: str = None):
        """获取资产列表"""
        from core.data_source_extensions import AssetType

        if asset_type == AssetType.STOCK_A:
            # 获取股票列表
            df = self.get_stock_list()
            if not df.empty:
                # 转换为标准格式
                if '市场' not in df.columns:
                    df['市场'] = 'A股'
                assets = df.assign(
                    symbol=df['代码'],
                    market=df['市场'],
                    asset_type='stock'
                ).rename(columns={'名称': 'name'})[['symbol', 'name', 'market', 'asset_type']].to_dict('records')
                return assets

        return []

    def get_kdata(self, symbol: str, freq: str = "D", start_date: str = None,
                  end_date: str = None, count: int = None, adjustment: str = 'none') -> pd.DataFrame:
        """获取K线数据 - 抽象方法实现
        
        Args:
            symbol: 股票代码
            freq: 频率
            start_date: 开始日期
            end_date: 结束日期
            count: 数据条数
            adjustment: 复权类型 ('qfq', 'hfq', 'none')
        """
        try:
            # 标准化股票代码
            normalized_symbol = self._normalize_stock_code(symbol)

            # 频率映射
            freq_map = {
                'D': 'daily',
                'd': 'daily',
                '1d': 'daily',
                'daily': 'daily',
                '1': 'daily',
                'W': 'weekly',
                'w': 'weekly',
                '1w': 'weekly',
                'weekly': 'weekly',
                'M': 'monthly',
                'm': 'monthly',
                '1M': 'monthly',
                'monthly': 'monthly',
                '1m': '1min',
                '5m': '5min',
                '15m': '15min',
                '30m': '30min',
                '60m': '60min',
                '1H': '60min',
                '1h': '60min',
                '1min': '1min',
                '5min': '5min',
                '15min': '15min',
                '30min': '30min',
                '60min': '60min'
            }

            if freq not in freq_map:
                logger.warning(f"东方财富未知周期: {freq!r}")
                return _empty_marked('unknown_period')
            period = freq_map[freq]

            # 调用内部的get_kline_data方法，传递复权参数
            return self.get_kline_data(
                symbol=normalized_symbol,
                period=period,
                start_date=start_date,
                end_date=end_date,
                adjustment=adjustment
            )

        except Exception as e:
            logger.error(f"东方财富获取K线数据失败: {symbol} - {str(e)}")
            return _empty_marked()

    def get_real_time_quotes(self, symbols: list) -> pd.DataFrame:
        """获取实时行情数据 - 抽象方法实现"""
        try:
            if not symbols:
                return _empty_marked()

            base_url = self.config.get('base_url', DEFAULT_CONFIG['base_url'])
            api = self.config.get('api_urls', DEFAULT_CONFIG['api_urls'])
            url = f"{base_url}{api['realtime']}"

            from core.symbol_identity import a_share_market_code as _amc
            _mkt_id = {'SH': '1', 'SZ': '0', 'BJ': '2'}
            _seen=set(); _secids=[]; _failed=[]
            for _s in symbols:
                _m,_c=_amc(_s)
                if _m is None:
                    _failed.append(str(_s)); continue
                _secid=f"{_mkt_id[_m]}.{_c}"
                if _secid not in _seen:
                    _seen.add(_secid); _secids.append(_secid)
            if not _secids:
                _e=_empty_marked('unknown_market'); _e.attrs['failed_symbols']=_failed; return _e
            secids = ','.join(_secids)

            params = {
                'fltt': '2',
                'fields': 'f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13,f14,f15,f16,f17,f18',
                'secids': secids,
                '_': str(int(time.time() * 1000))
            }

            response = self.session.get(url, params=params, timeout=self.timeout, stream=True, allow_redirects=False)
            if response.status_code == 200:
                data = response_json_capped(response)  # 流式封顶10MiB
                if data.get('data') and data['data'].get('diff'):
                    df = pd.DataFrame(data['data']['diff'])
                    # 身份互核:f12代码+f13市场须在请求集内,错票整批拒绝
                    _want={x.split('.',1)[1]:x.split('.',1)[0] for x in _secids}
                    if 'f12' in df.columns:
                        for _,_r in df.iterrows():
                            _c=str(_r.get('f12') or '').zfill(6)
                            if _c not in _want or ('f13' in df.columns and str(_r.get('f13')) not in (_want[_c], _want[_c]+'.0')):
                                _e=_empty_marked('identity_mismatch'); _e.attrs['failed_symbols']=_failed; return _e
                    if _failed:
                        df.attrs['partial']=True; df.attrs['failed_symbols']=_failed
                    return df

            logger.warning("东方财富实时行情获取失败")
            return _empty_marked()
        except Exception as e:
            logger.error(f"东方财富获取实时行情失败: {str(e)}")
            return _empty_marked()

    @property
    def plugin_info(self):
        """插件信息 - 抽象属性实现"""
        from core.data_source_extensions import PluginInfo, AssetType
        from core.plugin_types import DataType

        return PluginInfo(
            id='data_sources.eastmoney_plugin',
            name='东方财富数据源',
            version='1.0.0',
            description='东方财富股票数据获取插件',
            author='FactorWeave Team',
            supported_asset_types=[AssetType.STOCK_A],
            supported_data_types=[DataType.HISTORICAL_KLINE, DataType.REAL_TIME_QUOTE, DataType.FUNDAMENTAL],
            capabilities={
                'supported_assets': [AssetType.STOCK_A],
                'supported_frequencies': ['1min', '5min', '15min', '30min', '60min', 'daily', 'weekly', 'monthly'],
                'requires_auth': False,
                'rate_limit': '100/minute'
            }
        )

    def get_stock_list(self) -> pd.DataFrame:
        """获取股票列表 (分页拉全; 旧单页 pz=5000 在全市场 >5000
        只时静默截断)。volume 东财口径为手, 出口统一为股。"""
        try:
            self.request_count += 1
            base_url = self.config.get('base_url', DEFAULT_CONFIG['base_url'])
            api = self.config.get('api_urls', DEFAULT_CONFIG['api_urls'])
            url = f"{base_url}{api['stock_list']}"
            page_size = 1000
            rows = []
            total = None
            page = 1
            while True:
                params = {
                    'pn': str(page), 'pz': str(page_size),
                    'po': '1', 'np': '1', 'fltt': '2', 'invt': '2',
                    'fid': 'f3',
                    'fs': 'm:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81',  # +北交所段
                    'fields': 'f12,f13,f14,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f15,f16,f17,f18,f23'
                }
                response = self.session.get(url, params=params, timeout=self.timeout, stream=True, allow_redirects=False)
                if response.status_code != 200:
                    raise Exception(f"API请求失败: {response.status_code}")
                data = response_json_capped(response)  # 流式封顶10MiB
                payload = (data or {}).get('data') or {}
                diff = payload.get('diff') or []
                if total is None:
                    total = payload.get('total')
                rows.extend(diff)
                if not diff or len(diff) < page_size:
                    break
                # total 非法不 int() 崩成空表,留待下方标 partial
                _total_int = total if isinstance(total, int) and not isinstance(total, bool) else None
                if _total_int is not None and len(rows) >= _total_int:
                    break
                page += 1
                if page > 50:  # 防死循环上限, 截断明示
                    logger.warning(f"股票列表分页达上限, 已取 {len(rows)} 条")
                    break
            if not rows:
                return _empty_marked()
            df = pd.DataFrame(rows).rename(columns={
                'f12': 'code', 'f13': 'market_id', 'f14': 'name', 'f2': 'close',
                'f3': 'pct_change', 'f4': 'change', 'f5': 'volume',
                'f6': 'amount', 'f7': 'amplitude', 'f8': 'turnover',
                'f9': 'pe_ratio', 'f10': 'volume_ratio', 'f11': 'total_mv',
                'f15': 'high', 'f16': 'low', 'f17': 'open',
                'f18': 'pre_close', 'f23': 'pb_ratio'})
            numeric_cols = ['close', 'pct_change', 'change', 'volume', 'amount',
                            'amplitude', 'turnover', 'pe_ratio', 'volume_ratio',
                            'total_mv', 'high', 'low', 'open', 'pre_close', 'pb_ratio']
            for col in numeric_cols:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors='coerce')
            if 'volume' in df.columns:
                df['volume'] = df['volume'] * 100  # 手 -> 股
            _raw_n = len(df)
            # 身份/数值门:空码空名/非有限价/负量额垃圾行剔除并标partial
            df['code'] = df['code'].fillna('').astype(str).str.strip().str.zfill(6)
            df['name'] = df['name'].fillna('').astype(str).str.strip()
            _mkt_map = {'1': 'SH', '0': 'SZ', '2': 'BJ'}
            if 'market_id' in df.columns:
                df['market'] = df['market_id'].astype(str).str.replace(r'\.0$', '', regex=True).map(_mkt_map)
            else:
                df['market'] = None
            _bad = (df['code'].str.fullmatch(r'\d{6}') != True) | (df['name'] == '') \
                | df['market'].isna()
            for _nc in ('close', 'volume', 'amount'):
                if _nc in df.columns:
                    _v = pd.to_numeric(df[_nc], errors='coerce')
                    _bad = _bad | ~np.isfinite(_v.astype(float)) | (_v < 0)
            _dropped = int(_bad.sum())
            df = df[~_bad].copy()
            df['symbol'] = df['code'] + '.' + df['market']
            _dup = int(df.duplicated(subset=['symbol']).sum())
            df = df.drop_duplicates(subset=['symbol'], keep='first')
            _partial = _dropped > 0 or _dup > 0 or page > 50
            # 分页截断/total 未知或非法一律标 partial/degraded,
            # 不得把未知完整性冒充全量列表
            if total is None or isinstance(total, bool) or not isinstance(total, int) or total < 0:
                _partial = True
                logger.warning(f"股票列表 total 未知/非法({total!r}),完整性未证标partial")
            elif len(df) < total:
                _partial = True
                logger.warning(
                    f"股票列表不完整: {len(df)}/{total} (分页未取全/垃圾行剔除)")
            if _partial:
                df.attrs['partial'] = True
                df.attrs['degraded'] = True
                df.attrs['dropped_rows'] = _dropped + _dup
                df.attrs['expected_total'] = total
            if df.empty:
                return _empty_marked('stock_list_all_invalid')
            logger.info(f"获取东方财富股票列表成功，共 {len(df)} 只股票"
                        + ("(partial)" if _partial else ""))
            return df
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"获取股票列表失败: {e}")
            return _empty_marked()

    def _normalize_stock_code(self, symbol: str) -> str:
        """身份校验后返裸码;冲突/未知返''由调用方空标记拒绝。
        禁止先剥前后缀再猜市场(000001.SH冒充深市个股)。"""
        from core.symbol_identity import a_share_market_code
        _m, _code = a_share_market_code(symbol)
        return _code

    def get_kline_data(self, symbol: str, period: str = 'daily',
                       start_date: str = None, end_date: str = None,
                       adjustment: str = 'none') -> pd.DataFrame:
        """获取K线数据
        
        Args:
            symbol: 股票代码
            period: 周期
            start_date: 开始日期
            end_date: 结束日期
            adjustment: 复权类型 ('qfq', 'hfq', 'none')
        """
        try:
            self.request_count += 1

            # 标准化股票代码格式
            normalized_code = self._normalize_stock_code(symbol)
            self.logger.info(f"股票代码标准化: {symbol} -> {normalized_code}")

            # 处理股票代码
            if '.' in normalized_code:
                code = normalized_code.split('.')[0]
            else:
                code = normalized_code

            # 确定市场代码 (R3 单源 infer_market; 900沪市B股非北交所)
            from core.quant_rules import infer_market as _im3
            _m = _im3(code)
            if _m is None:
                return _empty_marked("unknown_market")
            market_code = f"{ {'SH':'1','SZ':'0','BJ':'2'}[_m] }.{code}"

            # 周期映射
            period_mapping = {
                '1min': '1',
                '5min': '5',
                '15min': '15',
                '30min': '30',
                '60min': '60',
                'daily': '101',
                'weekly': '102',
                'monthly': '103',
                'D': '101', 'd': '101', '1d': '101',
                'W': '102', 'w': '102', '1w': '102',
                'M': '103', 'm': '103', '1M': '103',
                '1m': '1', '5m': '5', '15m': '15', '30m': '30', '60m': '60',
                '1H': '60', '1h': '60'
            }

            if period not in period_mapping:
                logger.warning(f"东方财富未知周期: {period!r}")
                return _empty_marked('unknown_period')
            klt = period_mapping[period]

            # 复权类型映射
            adjustment_map = {'qfq': '1', 'hfq': '2', 'none': '0'}
            if adjustment not in adjustment_map:
                # 未知/'both' 拒绝: 旧式默认不复权/前复权却按请求
                # 值标 adj_type, 价格与标签名实不符
                logger.warning(f"东方财富未知复权类型: {adjustment!r}")
                return _empty_marked()
            fqt = adjustment_map[adjustment]

            base_url = self.config.get('base_url', DEFAULT_CONFIG['base_url'])
            api = self.config.get('api_urls', DEFAULT_CONFIG['api_urls'])
            url = f"{base_url}{api['kline']}"
            params = {
                'secid': market_code,
                'ut': 'fa5fd1943c7b386f172d6893dbfba10b',
                'fields1': 'f1,f2,f3,f4,f5,f6',
                'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61',
                'klt': klt,
                'fqt': fqt,  # 动态复权参数
                'beg': start_date or '0',
                'end': end_date or '20500101'
            }

            response = self.session.get(url, params=params, timeout=self.timeout, stream=True, allow_redirects=False)

            if response.status_code == 200:
                data = response_json_capped(response)  # 流式封顶10MiB
                if data and 'data' in data and data['data']:
                    klines = data['data']['klines']

                    if klines:
                        # 解析K线数据
                        records = [
                            {
                                'datetime': parts[0],
                                'open': float(parts[1]),
                                'close': float(parts[2]),
                                'high': float(parts[3]),
                                'low': float(parts[4]),
                                'volume': int(parts[5]) * 100,  # 手->股
                                'amount': float(parts[6]),
                                'amplitude': float(parts[7]) if len(parts) > 7 else 0,
                                'pct_change': float(parts[8]) if len(parts) > 8 else 0,
                                'change': float(parts[9]) if len(parts) > 9 else 0,
                                'turnover': float(parts[10]) if len(parts) > 10 else 0
                            }
                            for parts in (kline.split(',') for kline in klines)
                            if len(parts) >= 11
                        ]

                        df = pd.DataFrame(records)
                        if not df.empty:
                            df['datetime'] = pd.to_datetime(df['datetime'])
                            df = df.set_index('datetime')
                            
                            # 添加复权类型标识
                            df['adj_type'] = adjustment
                            df['adj_source'] = 'plugin'
                            
                            logger.info(f"获取 {symbol} K线数据成功，共 {len(df)} 条记录，复权类型: {adjustment}")
                            return df

            raise Exception("无法获取K线数据")

        except Exception as e:
            self.last_error = str(e)
            logger.error(f"获取K线数据失败 {symbol}: {e}")
            return _empty_marked()

    def get_statistics(self) -> Dict[str, Any]:
        """获取统计信息"""
        return {
            'total_requests': self.request_count,
            # 无真实成功/耗时计数: 明示未知, 不编造 1.0/0.8/0.3
            'success_rate': None,
            'avg_response_time': None,
            'last_update': datetime.now().isoformat(),
            'last_error': self.last_error,
            'supported_markets': list(self.supported_markets.keys()),
            'api_status': 'connected' if self.is_connected() else 'disconnected'
        }

    def get_plugin_info(self) -> PluginInfo:
        """获取插件基本信息"""
        return PluginInfo(
            id="eastmoney_stock",
            name="东方财富股票数据源",
            version=self.version,
            description=self.description,
            author="FactorWeave-Quant 团队",
            supported_asset_types=[AssetType.STOCK_A, AssetType.SECTOR],
            supported_data_types=[DataType.HISTORICAL_KLINE, DataType.REAL_TIME_QUOTE, DataType.SECTOR_FUND_FLOW, DataType.FUNDAMENTAL],
            capabilities={
                "markets": ["SH", "SZ"],
                "frequencies": ["1m", "5m", "15m", "30m", "60m", "D", "W", "M"],
                "real_time_support": True,
                "historical_data": True,
                "max_history_years": 10,
                "sector_fund_flow": True,  # 支持板块资金流
                "fundamental_data": True  # 支持基本面数据
            }
        )

    def get_supported_data_types(self) -> List[DataType]:
        """获取支持的数据类型列表"""
        return [DataType.HISTORICAL_KLINE, DataType.REAL_TIME_QUOTE, DataType.SECTOR_FUND_FLOW]

    def get_supported_adjustment_types(self) -> List[str]:
        """
        获取支持的复权类型列表

        Returns:
            List[str]: 支持的复权类型 ['qfq', 'hfq', 'none', 'both']
        """
        return ['qfq', 'hfq', 'none']

    def shutdown(self) -> None:
        """关闭插件，释放资源"""
        try:
            if hasattr(self, '_disconnect_wind'):
                self._disconnect_wind()
        except Exception as e:
            self.logger.error(f"插件关闭失败: {e}")
        finally:
            try:
                if getattr(self,'session',None): self.session.close()
            except Exception: pass
            self.session=None; self.initialized=False; self._probe_ok_at=None
            try: self.plugin_state=PluginLifecycle.STOPPED
            except Exception: pass

    def fetch_data(self, symbol: str, data_type: str,
                   start_date: Optional[datetime] = None,
                   end_date: Optional[datetime] = None,
                   **kwargs) -> pd.DataFrame:
        """获取数据"""
        try:

            if data_type == "historical_kline":
                if start_date is None:
                    start_date = datetime.now() - timedelta(days=30)
                if end_date is None:
                    end_date = datetime.now()

                kline_data = self.get_kline_data(
                    symbol, period=kwargs.get('frequency', '1d'),
                    start_date=start_date, end_date=end_date)

                # 转换为DataFrame格式
                if kline_data:
                    data = []
                    for kline in kline_data:
                        data.append({
                            'datetime': kline.timestamp,
                            'open': kline.open,
                            'high': kline.high,
                            'low': kline.low,
                            'close': kline.close,
                            'volume': kline.volume
                        })
                    return pd.DataFrame(data)
                else:
                    return _empty_marked()
            else:
                return _empty_marked()

        except Exception as e:
            self.logger.error(f"数据获取失败: {e}")
            return _empty_marked()

    def get_real_time_data(self, symbols: List[str]) -> Dict[str, Any]:
        """获取实时数据"""
        result = {}; _failed = []
        try:
            for symbol in symbols:
                try:
                    market_data = self.get_market_data(symbol)
                except Exception as _e1:
                    _failed.append(symbol); continue
                if market_data:
                    result[symbol] = {
                        'symbol': symbol,
                        'price': market_data.current_price,
                        'open': market_data.open_price,
                        'high': market_data.high_price,
                        'low': market_data.low_price,
                        'volume': market_data.volume,
                        'change': market_data.change_amount,
                        'change_pct': market_data.change_percent,
                        'timestamp': market_data.timestamp.isoformat()
                    }
            if _failed or len(result) < len(symbols):
                result['_failed_symbols'] = _failed or [s for s in symbols if s not in result]
                result['_degraded'] = True
            return result
        except Exception as e:
            self.logger.error(f"实时数据获取失败: {e}")
            self.last_error = str(e)
            return {'_error': str(e), '_degraded': True}

    def get_fundamental_data(self, symbol: str) -> Dict[str, Any]:
        """获取股票基本面数据（股本、财务指标等）

        Args:
            symbol: 股票代码（如'000001'）

        Returns:
            Dict[str, Any]: 包含基本面数据的字典
                - total_shares: 总股本（股）
                - circulating_shares: 流通股本（股）
                - total_market_cap: 总市值（元）
                - circulating_market_cap: 流通市值（元）
                - industry: 所属行业
                - list_date: 上市日期（YYYYMMDD格式）
                - pe_ratio: 市盈率
                - pb_ratio: 市净率
                - roe: 净资产收益率
                - roa: 总资产收益率
                - debt_ratio: 负债率
        """
        try:
            import time
            import requests
            
            # 检查缓存
            cache_key = f"fundamental_{symbol}"
            if hasattr(self, 'cached_fundamental_data') and cache_key in self.cached_fundamental_data:
                _data, _ts = self.cached_fundamental_data[cache_key]
                if is_fresh_dt(_ts, 3600):
                    import copy as _copy
                    return _copy.deepcopy(_data)  # 活引用隔离

            self.logger.info(f"从东方财富获取股票 {symbol} 的基本面数据...")

            # 添加请求延迟，避免触发反爬虫机制
            time.sleep(1.0)

            fundamental_data = {}
            def _fund_float(_v, _scale=1.0):
                # float 转换前拒 bool/非有限:True 不得变 1.0 股本/ROE
                if _v is None or (isinstance(_v, str) and _v.strip() in ('', '-')):
                    return None
                if isinstance(_v, bool) or (isinstance(_v, str) and _v.strip().lower() in ('nan', 'inf', '-inf')):
                    fundamental_data['degraded'] = 'bool_or_invalid_fundamental_value'
                    return None
                try:
                    import math as _mf
                    _f = float(_v) / _scale
                except (ValueError, TypeError):
                    fundamental_data['degraded'] = 'bool_or_invalid_fundamental_value'
                    return None
                if not _mf.isfinite(_f):
                    fundamental_data['degraded'] = 'bool_or_invalid_fundamental_value'
                    return None
                return _f

            # 标准化股票代码
            normalized_code = self._normalize_stock_code(symbol)
            if not normalized_code:
                return {'error':'unknown_market','degraded':True}

            # 尝试获取个股基本信息（使用东方财富API）
            try:
                # 东方财富个股信息API
                url = f"{self.config['base_url']}/api/datacenter/get"
                params = {
                    'type': 'RPTA_APP_BS_TREND',
                    'sty': 'ALL',
                    'token': '894050c764c3c4b3ed01527b998f5d0',
                    'filter': f"(SECUCODE=\"{normalized_code}\")",
                    'p': '1',
                    'ps': '500'
                }

                response = self.session.get(url, params=params, timeout=self.timeout, stream=True, allow_redirects=False)
                if 300 <= response.status_code < 400:
                    raise Exception(f'东财重定向拒绝(不跟随3xx): HTTP {response.status_code}')
                response.raise_for_status()
                data = response_json_capped(response)  # 流式封顶10MiB

                if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(data.get('success'), default=False) and data.get('result') and data['result'].get('data'):
                    items = data['result']['data']
                    if items and len(items) > 0:
                        # 迭代125: 按报告期排序取最新,记录报告期/公告日PIT
                        def _rd(_it):
                            return str(_it.get('REPORT_DATE') or _it.get('REPORTDATE') or '')
                        from core.symbol_identity import symbols_match as _sm
                        from datetime import date as _date
                        def _ok_item(_it):
                            _ids=[_it.get(k) for k in ('SECUCODE','SECURITY_CODE','CODE','symbol','code','stock_code','ts_code') if k in _it]
                            if not _ids or any(v is None or isinstance(v,bool) or str(v).strip().lower() in ('','nan','none','<na>') or not _sm(str(v), symbol) for v in _ids): return False
                            if any(not _sm(str(a),str(b)) for i,a in enumerate(_ids) for b in _ids[i+1:]): return False
                            for _dk in ('REPORT_DATE','REPORTDATE','NOTICE_DATE','NOTICEDATE'):
                                _dv=str(_it.get(_dk) or '')[:10]
                                if _dv:
                                    try:
                                        if _date.fromisoformat(_dv)>_date.today(): return False
                                    except ValueError: return False
                            return True
                        _raw_items=[i for i in items if isinstance(i, dict)]
                        items = sorted([i for i in _raw_items if _ok_item(i)], key=_rd, reverse=True)
                        if len(items)<len(_raw_items): fundamental_data['degraded']='identity_or_future_rows_dropped'
                        if not items: raise ValueError('基本面行身份/时点全不合格')
                        item = items[0]
                        if _rd(item):
                            fundamental_data['report_period'] = _rd(item)[:10]
                        _nd = item.get('NOTICE_DATE') or item.get('NOTICEDATE')
                        fundamental_data['announcement_date'] = str(_nd)[:10] if _nd else None
                        fundamental_data['pit_known'] = bool(_nd)
                        
                        # 提取总股本
                        if 'TOTAL_SHARES' in item:
                            fundamental_data['total_shares'] = _fund_float(item['TOTAL_SHARES'])

                        # 提取流通股本
                        if 'FLOAT_SHARES' in item:
                            fundamental_data['circulating_shares'] = _fund_float(item['FLOAT_SHARES'])

                        # 提取总市值
                        if 'TOTAL_MARKET_CAP' in item:
                            fundamental_data['total_market_cap'] = _fund_float(item['TOTAL_MARKET_CAP'])

                        # 提取流通市值
                        if 'FLOAT_MARKET_CAP' in item:
                            fundamental_data['circulating_market_cap'] = _fund_float(item['FLOAT_MARKET_CAP'])

                        # 提取行业信息
                        _ind=item.get('INDUSTRY')
                        fundamental_data['industry'] = str(_ind).strip() if _ind is not None and str(_ind).strip() not in ('','None','-','nan') else None

                        # 提取上市日期
                        if 'LIST_DATE' in item:
                            fundamental_data['list_date'] = str(item['LIST_DATE'])

                        self.logger.debug(f"成功获取个股基本信息: {symbol}")
            except Exception as e:
                self.logger.warning(f"获取个股基本信息失败: {e}")

            # 尝试获取财务指标数据
            try:
                time.sleep(0.5)
                
                # 东方财富财务指标API
                url = f"{self.config['base_url']}/api/datacenter/get"
                params = {
                    'type': 'RPTA_APP_BS_TREND',
                    'sty': 'ALL',
                    'token': '894050c764c3c4b3ed01527b998f5d0',
                    'filter': f"(SECUCODE=\"{normalized_code}\")",
                    'p': '1',
                    'ps': '500'
                }

                response = self.session.get(url, params=params, timeout=self.timeout, stream=True, allow_redirects=False)
                if 300 <= response.status_code < 400:
                    raise Exception(f'东财重定向拒绝(不跟随3xx): HTTP {response.status_code}')
                response.raise_for_status()
                data = response_json_capped(response)  # 流式封顶10MiB

                if __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(data.get('success'), default=False) and data.get('result') and data['result'].get('data'):
                    items = data['result']['data']
                    if items and len(items) > 0:
                        # 迭代125: 按报告期排序取最新,记录报告期/公告日PIT
                        def _rd(_it):
                            return str(_it.get('REPORT_DATE') or _it.get('REPORTDATE') or '')
                        from core.symbol_identity import symbols_match as _sm
                        from datetime import date as _date
                        def _ok_item(_it):
                            _ids=[_it.get(k) for k in ('SECUCODE','SECURITY_CODE','CODE','symbol','code','stock_code','ts_code') if k in _it]
                            if not _ids or any(v is None or isinstance(v,bool) or str(v).strip().lower() in ('','nan','none','<na>') or not _sm(str(v), symbol) for v in _ids): return False
                            if any(not _sm(str(a),str(b)) for i,a in enumerate(_ids) for b in _ids[i+1:]): return False
                            for _dk in ('REPORT_DATE','REPORTDATE','NOTICE_DATE','NOTICEDATE'):
                                _dv=str(_it.get(_dk) or '')[:10]
                                if _dv:
                                    try:
                                        if _date.fromisoformat(_dv)>_date.today(): return False
                                    except ValueError: return False
                            return True
                        _raw_items=[i for i in items if isinstance(i, dict)]
                        items = sorted([i for i in _raw_items if _ok_item(i)], key=_rd, reverse=True)
                        if len(items)<len(_raw_items): fundamental_data['degraded']='identity_or_future_rows_dropped'
                        if not items: raise ValueError('基本面行身份/时点全不合格')
                        item = items[0]
                        if _rd(item):
                            fundamental_data['report_period'] = _rd(item)[:10]
                        _nd = item.get('NOTICE_DATE') or item.get('NOTICEDATE')
                        fundamental_data['announcement_date'] = str(_nd)[:10] if _nd else None
                        fundamental_data['pit_known'] = bool(_nd)
                        
                        # 提取净资产收益率
                        if 'ROE' in item:
                            fundamental_data['roe'] = _fund_float(item['ROE'], 100.0)

                        # 提取总资产收益率
                        if 'ROA' in item:
                            fundamental_data['roa'] = _fund_float(item['ROA'], 100.0)

                        # 提取资产负债率
                        if 'DEBT_RATIO' in item:
                            fundamental_data['debt_ratio'] = _fund_float(item['DEBT_RATIO'], 100.0)

                        self.logger.debug(f"成功获取财务指标数据: {symbol}")
            except Exception as e:
                self.logger.warning(f"获取财务指标数据失败: {e}")

            # 尝试获取估值指标（PE、PB等）
            try:
                time.sleep(0.5)
                
                # 东方财富实时行情API（包含估值指标）
                url = f"{self.config['base_url']}/api/qt/stock/get"
                from core.symbol_identity import a_share_market_code as _amc2
                _fm,_fc=_amc2(symbol)
                params = {
                    'secid': f"{ {'SH':'1','SZ':'0','BJ':'2'}.get(_fm,'') }.{_fc}",
                    'fields': 'f43,f57,f58,f169,f170,f46,f60,f162,f167,f168,f169,f170'
                }

                response = self.session.get(url, params=params, timeout=self.timeout, stream=True, allow_redirects=False)
                if 300 <= response.status_code < 400:
                    raise Exception(f'东财重定向拒绝(不跟随3xx): HTTP {response.status_code}')
                response.raise_for_status()
                data = response_json_capped(response)  # 流式封顶10MiB

                if data.get('data') and data.get('data'):
                    item = data['data']
                    from core.symbol_identity import symbols_match as _sm2
                    if not item.get('f57') or isinstance(item.get('f57'), bool) or not _sm2(str(item.get('f57')), symbol):
                        raise ValueError('估值接口无身份/错票拒绝')
                    
                    # 提取市盈率/市净率:f162=市盈率(动) f167=市净率,东财x100缩放;
                    # f43是最新价 f57是代码,旧版读错冒充估值
                    import math as _m
                    for _key, _field in (('f162', 'pe_ratio'), ('f167', 'pb_ratio')):
                        _v = item.get(_key)
                        if _v is None or _v == '-' or isinstance(_v, bool):
                            continue
                        try:
                            _fv = float(_v) / 100.0
                        except (ValueError, TypeError):
                            continue
                        if _m.isfinite(_fv):
                            fundamental_data[_field] = _fv

                        self.logger.debug(f"成功获取估值指标数据: {symbol}")
            except Exception as e:
                self.logger.warning(f"获取估值指标数据失败: {e}")

            # 迭代121: NaN 数值字段不得计入核心字段/入缓存(与 akshare 对齐)
            import math as _m121
            for _k in list(fundamental_data):
                _v = fundamental_data[_k]
                if isinstance(_v, float) and not _m121.isfinite(_v):
                    fundamental_data[_k] = None
            for _pk in ('total_shares','circulating_shares','total_market_cap','circulating_market_cap'):
                _pv=fundamental_data.get(_pk)
                if isinstance(_pv,(int,float)) and (not _m121.isfinite(_pv) or _pv<=0):
                    fundamental_data[_pk]=None; fundamental_data['degraded']='nonpositive_shares_or_cap'
            if fundamental_data.get('circulating_shares') and fundamental_data.get('total_shares') and fundamental_data['circulating_shares']>fundamental_data['total_shares']:
                fundamental_data['circulating_shares']=None; fundamental_data['degraded']='circulating_exceeds_total'
            from core.symbol_identity import a_share_market_code as _amc3
            _fm3,_fc3=_amc3(symbol)
            fundamental_data['symbol']=_fc3; fundamental_data['code']=_fc3; fundamental_data['market']=_fm3
            def _core_ok(_k):
                _v = fundamental_data.get(_k)
                if _v is None:
                    return False
                if isinstance(_v, bool):
                    return False
                if isinstance(_v, (int, float)):
                    return _m121.isfinite(_v)
                return bool(str(_v).strip())
            _core = [k for k in ('total_shares','total_market_cap','industry','roe','pe_ratio')
                     if _core_ok(k)]
            if not _core:
                self.logger.warning(f"基本面全段失败,不缓存不报成功: {symbol}")
                self.last_error = 'fundamental_all_failed'
                return {'error': 'fundamental_all_failed', 'degraded': True}
            fundamental_data['data_source'] = 'eastmoney'
            fundamental_data['fetched_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')  # 迭代129: 抓取时刻非数据时点
            if len(_core) < 3 and not fundamental_data.get('degraded'):
                fundamental_data['degraded'] = 'partial_fundamental'
            if not fundamental_data.get('degraded'):
                if not hasattr(self, 'cached_fundamental_data'):
                    self.cached_fundamental_data = {}
                import copy as _copy
                self.cached_fundamental_data[cache_key] = (_copy.deepcopy(fundamental_data), datetime.now())
                while len(self.cached_fundamental_data) > 512:
                    self.cached_fundamental_data.pop(next(iter(self.cached_fundamental_data)))
            return fundamental_data

        except Exception as e:
            self.logger.error(f"从东方财富获取股票 {symbol} 的基本面数据失败: {e}")
            self.last_error = str(e)
            return {'error': str(e), 'degraded': True}

    @staticmethod
    def _safe_float(v, scale=1.0):
        """东财字段解析:'-'/缺失/非法->NaN不填0冒充平盘无流入"""
        import math as _m
        if v is None or v == '-' or isinstance(v, bool):
            return float('nan')
        try:
            _f = float(v) / scale
        except (ValueError, TypeError):
            return float('nan')
        return _f if _m.isfinite(_f) else float('nan')

    @staticmethod
    def _fund_as_of(raw):
        """东财 f124 更新戳(epoch s/ms) -> ISO 字符串;缺失/非法/未来>300s 返 None。"""
        import math as _m
        if raw is None or isinstance(raw, bool) or raw == '-':
            return None
        try:
            _v = float(raw)
        except (TypeError, ValueError):
            return None
        if not _m.isfinite(_v) or _v <= 0:
            return None
        if abs(_v) >= 1e11:
            _v /= 1000.0
        if _v > time.time() + 300:
            return None
        return datetime.fromtimestamp(_v).strftime('%Y-%m-%d %H:%M:%S')

    def _ensure_fund_session(self):
        if not hasattr(self, 'session') or self.session is None:
            self.session = _EastMoneySession()
            self.session.headers.update({
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Accept': 'application/json, text/plain, */*',
                'Referer': 'http://data.eastmoney.com/',
            })
        return self.session

    def get_sector_fund_flow_data(self, symbol: str = "sector", **kwargs) -> pd.DataFrame:
        """板块资金流:按 total 分页拉全(pz=100 只取首页会漏板块),
        去重/坏行计数披露,as_of 取 f124 源戳,缺失标 degraded。"""
        try:
            self.logger.info("获取东方财富板块资金流数据")
            time.sleep(1.0)  # 保守延迟,避免触发反爬
            url = f"{self.config['base_url']}/api/qt/clist/get"
            self._ensure_fund_session()
            _timeout = self.config.get('timeout', 30)
            if isinstance(_timeout, bool) or not isinstance(_timeout, (int, float)) or not (0 < _timeout <= 300):
                _timeout = 30
            records, _seen = [], set()
            _total, _pages, _bad, _dup, _no_asof = None, 0, 0, 0, 0
            _page, _max_pages = 1, 50
            while _page <= _max_pages:
                params = {
                    'pn': _page, 'pz': 100, 'po': 1, 'np': 1,
                    'ut': 'bd1d9ddb04089700cf9c27f6f7426281',
                    'fltt': 2, 'invt': 2, 'fid': 'f62', 'fs': 'm:90+t:2',
                    'fields': 'f12,f14,f2,f3,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87,f124'
                }
                try:
                    response = self.session.get(url, params=params, timeout=_timeout, stream=True, allow_redirects=False)
                    if 300 <= response.status_code < 400:
                        raise Exception(f'东财重定向拒绝(不跟随3xx): HTTP {response.status_code}')
                    response.raise_for_status()
                    data = response_json_capped(response)
                except Exception as _e:
                    if records:
                        self.logger.warning(f"板块资金流第{_page}页失败,已取{len(records)}条标 partial: {_e}")
                        break
                    raise
                _pages += 1
                _payload = data.get('data') if isinstance(data, dict) else None
                if not isinstance(_payload, dict) or not isinstance(_payload.get('diff'), list):
                    if records:
                        break
                    self.logger.warning("未获取到板块资金流数据")
                    return _empty_marked('sector_fund_flow_empty')
                if _total is None:
                    _t = _payload.get('total')
                    if isinstance(_t, bool):
                        _total = None
                    else:
                        try:
                            _total = int(_t)
                            if _total < 0:
                                _total = None
                        except (TypeError, ValueError):
                            _total = None
                _diff = _payload['diff']
                if not _diff:
                    break
                for item in _diff:
                    if not isinstance(item, dict):
                        _bad += 1
                        continue
                    _code = str(item.get('f12') or '').strip()
                    _name = str(item.get('f14') or '').strip()
                    if not _code or not _name:
                        _bad += 1
                        continue
                    if _code in _seen:
                        _dup += 1
                        continue
                    _seen.add(_code)
                    _as_of = self._fund_as_of(item.get('f124'))
                    if _as_of is None:
                        _no_asof += 1
                    records.append({
                        'sector_code': _code, 'sector_name': _name,
                        'change_pct': self._safe_float(item.get('f3'), 100),
                        'main_net_inflow': self._safe_float(item.get('f62')),
                        'main_net_inflow_pct': self._safe_float(item.get('f184'), 100),
                        'super_large_net_inflow': self._safe_float(item.get('f66')),
                        'super_large_net_inflow_pct': self._safe_float(item.get('f69'), 100),
                        'large_net_inflow': self._safe_float(item.get('f72')),
                        'large_net_inflow_pct': self._safe_float(item.get('f75'), 100),
                        'medium_net_inflow': self._safe_float(item.get('f78')),
                        'medium_net_inflow_pct': self._safe_float(item.get('f81'), 100),
                        'small_net_inflow': self._safe_float(item.get('f84')),
                        'small_net_inflow_pct': self._safe_float(item.get('f87'), 100),
                        'as_of': _as_of,
                    })
                if _total is not None and len(_seen) + _bad + _dup >= _total:
                    break
                if len(_diff) < 100:
                    break
                _page += 1
            if not records:
                return _empty_marked('sector_fund_flow_no_valid_rows')
            df = pd.DataFrame(records)
            _partial = bool((_total is not None
                             and len(records) + _bad + _dup < _total)
                            or _page > _max_pages)
            _degraded = bool(_partial or _bad or _dup or _no_asof or _total is None)
            df.attrs.update({
                'total': _total, 'fetched_pages': _pages,
                'partial': _partial, 'degraded': _degraded,
                'bad_row_count': _bad, 'duplicate_count': _dup,
                'missing_as_of_count': _no_asof,
                'as_of': max((r['as_of'] for r in records if r['as_of']), default=None),
            })
            if _no_asof:
                df.attrs['stale_unknown'] = True
            self.logger.info(f"成功获取板块资金流数据，共 {len(df)} 条记录(total={_total})")
            return df
        except Exception as e:
            self.logger.error(f"获取板块资金流数据失败: {e}")
            return _empty_marked(str(e))

    def get_individual_fund_flow_data(self, symbol: str, **kwargs) -> pd.DataFrame:
        """个股资金流:未知市场请求前拒绝(不发 secid=''),核响应身份,
        日期未来/重复/乱序/坏行计数披露,不冒充干净数据。"""
        try:
            self.logger.info(f"获取个股 {symbol} 资金流数据")
            from core.symbol_identity import a_share_market_code as _amc
            _mkt, _code = _amc(symbol)
            if not _mkt or not _code:
                self.last_error = f'unknown_market_symbol:{symbol!r}'
                self.logger.warning(f"个股资金流未知市场拒绝发请求: {symbol!r}")
                return _empty_marked(self.last_error)
            _mkt_id = {'SH': '1', 'SZ': '0', 'BJ': '2'}[_mkt]
            url = f"{self.config['base_url']}/api/qt/stock/fflow/kline/get"
            params = {
                'lmt': 100, 'klt': 101, 'secid': f"{_mkt_id}.{_code}",
                'fields1': 'f1,f2,f3,f7',
                'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63'
            }
            self._ensure_fund_session()
            response = self.session.get(url, params=params,
                                        timeout=self.config.get('timeout', 30), stream=True, allow_redirects=False)
            if 300 <= response.status_code < 400:
                raise Exception(f'东财重定向拒绝(不跟随3xx): HTTP {response.status_code}')
            response.raise_for_status()
            data = response_json_capped(response)
            _payload = data.get('data') if isinstance(data, dict) else None
            if not isinstance(_payload, dict) or not _payload.get('klines'):
                self.logger.warning(f"未获取到个股 {symbol} 资金流数据")
                return _empty_marked('individual_fund_flow_empty')
            # 响应身份核对:code/market 任一出现必须与请求一致
            _resp_code = _payload.get('code')
            _identity_unverifiable = _resp_code in (None, '')
            if not _identity_unverifiable and str(_resp_code).strip() != _code:
                self.last_error = 'fund_flow_identity_mismatch'
                return _empty_marked(self.last_error)
            _resp_mkt = _payload.get('market')
            if _resp_mkt not in (None, '') and str(_resp_mkt).strip() != _mkt_id:
                self.last_error = 'fund_flow_market_mismatch'
                return _empty_marked(self.last_error)
            records, _seen_dates = [], set()
            _bad = _dup = _future = 0
            _today = datetime.now().date()
            for kline in _payload['klines']:
                if not isinstance(kline, str):
                    _bad += 1
                    continue
                parts = kline.split(',')
                if len(parts) < 13:
                    _bad += 1
                    continue
                try:
                    _d = datetime.strptime(parts[0].strip()[:10], '%Y-%m-%d').date()
                except ValueError:
                    _bad += 1
                    continue
                if _d > _today:
                    _future += 1
                    continue
                if _d in _seen_dates:
                    _dup += 1
                    continue
                _seen_dates.add(_d)
                records.append({
                    'date': _d.isoformat(),
                    'main_net_inflow': self._safe_float(parts[1]),
                    'small_net_inflow': self._safe_float(parts[2]),
                    'medium_net_inflow': self._safe_float(parts[3]),
                    'large_net_inflow': self._safe_float(parts[4]),
                    'super_large_net_inflow': self._safe_float(parts[5]),
                    'main_net_inflow_pct': self._safe_float(parts[6]),
                    'small_net_inflow_pct': self._safe_float(parts[7]),
                    'medium_net_inflow_pct': self._safe_float(parts[8]),
                    'large_net_inflow_pct': self._safe_float(parts[9]),
                    'super_large_net_inflow_pct': self._safe_float(parts[10]),
                    'close_price': self._safe_float(parts[11]),
                    'change_pct': self._safe_float(parts[12]),
                })
            if not records:
                return _empty_marked('individual_fund_flow_no_valid_rows')
            _dates = [r['date'] for r in records]
            _out_of_order = _dates != sorted(_dates)
            if _out_of_order:
                records.sort(key=lambda r: r['date'])
            df = pd.DataFrame(records)
            _degraded = bool(_bad or _dup or _future or _out_of_order
                             or _identity_unverifiable)
            df.attrs.update({
                'symbol': _code, 'market': _mkt,
                'as_of': max(_dates), 'degraded': _degraded,
                'partial': bool(_bad or _dup or _future),
                'bad_row_count': _bad, 'duplicate_count': _dup,
                'future_row_count': _future, 'out_of_order': _out_of_order,
                'identity_unverifiable': _identity_unverifiable,
            })
            self.logger.info(f"成功获取个股资金流数据，共 {len(df)} 条记录")
            return df
        except Exception as e:
            self.logger.error(f"获取个股资金流数据失败: {e}")
            return _empty_marked(str(e))

    def get_main_fund_flow_data(self, symbol: str = "index", **kwargs) -> pd.DataFrame:
        """主力资金流(三大指数):核响应指数身份/市场,缺指数标 partial,
        重复/未知/坏行计数披露,as_of 取 f124 源戳。"""
        try:
            self.logger.info("获取主力资金流数据")
            url = f"{self.config['base_url']}/api/qt/ulist.np/get"
            _expected = {'000001': '1', '399001': '0', '000300': '1'}
            params = {
                'fltt': 2, 'invt': 2,
                'fields': 'f12,f13,f14,f2,f3,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87,f124',
                'secids': '1.000001,0.399001,1.000300'
            }
            self._ensure_fund_session()
            response = self.session.get(url, params=params,
                                        timeout=self.config.get('timeout', 30), stream=True, allow_redirects=False)
            if 300 <= response.status_code < 400:
                raise Exception(f'东财重定向拒绝(不跟随3xx): HTTP {response.status_code}')
            response.raise_for_status()
            data = response_json_capped(response)
            _payload = data.get('data') if isinstance(data, dict) else None
            if not isinstance(_payload, dict) or not isinstance(_payload.get('diff'), list) \
                    or not _payload['diff']:
                self.logger.warning("未获取到主力资金流数据")
                return _empty_marked('main_fund_flow_empty')
            records, _seen = [], set()
            _bad = _dup = _no_asof = 0
            for item in _payload['diff']:
                if not isinstance(item, dict):
                    _bad += 1
                    continue
                _code = str(item.get('f12') or '').strip()
                if _code not in _expected:
                    _bad += 1  # 未知指数不冒充目标指数
                    continue
                _mkt = item.get('f13')
                if _mkt not in (None, '') and str(_mkt).strip() != _expected[_code]:
                    _bad += 1
                    continue
                if _code in _seen:
                    _dup += 1
                    continue
                _seen.add(_code)
                _as_of = self._fund_as_of(item.get('f124'))
                if _as_of is None:
                    _no_asof += 1
                records.append({
                    'index_code': _code,
                    'index_name': str(item.get('f14') or ''),
                    'current_price': self._safe_float(item.get('f2')),
                    'change_pct': self._safe_float(item.get('f3'), 100),
                    'main_net_inflow': self._safe_float(item.get('f62')),
                    'main_net_inflow_pct': self._safe_float(item.get('f184'), 100),
                    'super_large_net_inflow': self._safe_float(item.get('f66')),
                    'super_large_net_inflow_pct': self._safe_float(item.get('f69'), 100),
                    'large_net_inflow': self._safe_float(item.get('f72')),
                    'large_net_inflow_pct': self._safe_float(item.get('f75'), 100),
                    'medium_net_inflow': self._safe_float(item.get('f78')),
                    'medium_net_inflow_pct': self._safe_float(item.get('f81'), 100),
                    'small_net_inflow': self._safe_float(item.get('f84')),
                    'small_net_inflow_pct': self._safe_float(item.get('f87'), 100),
                    'as_of': _as_of,
                })
            if not records:
                return _empty_marked('main_fund_flow_no_valid_rows')
            _missing = sorted(set(_expected) - _seen)
            df = pd.DataFrame(records)
            df.attrs.update({
                'partial': bool(_missing), 'missing_index_codes': _missing,
                'degraded': bool(_missing or _bad or _dup or _no_asof),
                'bad_row_count': _bad, 'duplicate_count': _dup,
                'missing_as_of_count': _no_asof,
                'as_of': max((r['as_of'] for r in records if r['as_of']), default=None),
            })
            if _no_asof:
                df.attrs['stale_unknown'] = True
            self.logger.info(f"成功获取主力资金流数据，共 {len(df)} 条记录")
            return df
        except Exception as e:
            self.logger.error(f"获取主力资金流数据失败: {e}")
            return _empty_marked(str(e))

# 插件工厂函数


def create_plugin() -> IDataSourcePlugin:
    """创建插件实例"""
    return EastMoneyStockPlugin()


# 插件元数据
PLUGIN_METADATA = {
    "name": "东方财富股票数据源插件",
    "version": "1.0.0",
    "description": "提供东方财富高频实时数据和技术分析数据",
    "author": "FactorWeave-Quant 开发团队",
    "plugin_type": "data_source_stock",
    "asset_types": ["stock"],
    "data_types": ["historical_kline", "real_time_quote", "fundamental", "trade_tick"],
    "markets": ["SH", "SZ", "CYB", "KCB"],
    "config_schema": {
        "timeout": {
            "type": "integer",
            "default": 30,
            "description": "请求超时时间（秒）"
        },
        "max_retries": {
            "type": "integer",
            "default": 3,
            "description": "最大重试次数"
        }
    }
}


# 为EastMoneyStockPlugin添加网络配置方法
def _add_network_config_methods():
    """为东方财富插件添加网络配置方法"""

    def get_default_endpoints(self) -> List[NetworkEndpoint]:
        """获取默认网络端点配置"""
        return [
            NetworkEndpoint(
                name="eastmoney_primary",
                url="https://push2.eastmoney.com",
                description="东方财富主API",
                priority=10,
                timeout=30
            ),
            NetworkEndpoint(
                name="eastmoney_backup",
                url="https://push2his.eastmoney.com",
                description="东方财富备用API",
                priority=8,
                timeout=30
            ),
            NetworkEndpoint(
                name="eastmoney_mobile",
                url="https://mobileapi.eastmoney.com",
                description="东方财富移动API",
                priority=6,
                timeout=45
            ),
            NetworkEndpoint(
                name="eastmoney_overseas",
                url="https://global.eastmoney.com/api",
                description="东方财富海外API",
                priority=5,
                timeout=50
            )
        ]

    def get_network_config_schema(self) -> Dict[str, Any]:
        """获取网络配置架构"""
        return {
            "endpoints": {
                "title": "数据端点",
                "description": "东方财富数据获取端点",
                "categories": {
                    "primary": "主要API端点",
                    "backup": "备用端点",
                    "mobile": "移动端API",
                    "overseas": "海外API"
                }
            },
            "rate_limit": {
                "title": "频率限制",
                "description": "请求频率控制设置",
                "default_requests_per_minute": 60,
                "default_request_delay": 1.0,
                "recommended_max_requests": 100
            },
            "proxy": {
                "title": "代理设置",
                "description": "代理服务器配置",
                "support_types": ["http", "https", "socks5"]
            }
        }

    def apply_network_config(self, config: PluginNetworkConfig) -> bool:
        """应用网络配置:先全校验后原子应用,失败不半应用/不清旧探活。"""
        try:
            if config is None:
                self.logger.error("应用网络配置失败: config为空")
                return False
            _endpoints = getattr(config, 'endpoints', None)
            if not isinstance(_endpoints, (list, tuple)) or not _endpoints:
                self.logger.error("应用网络配置失败: endpoints为空拒绝")
                return False
            # 全校验:任一端点非法整包拒绝(不挑好的静默吞坏的)
            _validated = []
            for _e in _endpoints:
                _url = _validate_eastmoney_url(getattr(_e, 'url', None), base=True)
                _prio = getattr(_e, 'priority', 0)
                if isinstance(_prio, bool) or not isinstance(_prio, (int, float)):
                    raise ValueError("endpoint priority须数值")
                _et = getattr(_e, 'timeout', None)
                if _et is not None and (isinstance(_et, bool)
                                        or not isinstance(_et, (int, float))
                                        or int(_et) != _et or not (1 <= _et <= 300)):
                    raise ValueError("endpoint timeout须1..300整数")
                _eh = getattr(_e, 'headers', None)
                if _eh is not None and (not isinstance(_eh, dict) or not all(
                        isinstance(k, str) and isinstance(v, str)
                        for k, v in _eh.items())):
                    raise ValueError("endpoint headers须dict[str,str]")
                _validated.append((_prio, _e, _url))
            _headers = getattr(config, 'custom_headers', None) or getattr(config, 'default_headers', None) or {}
            if not isinstance(_headers, dict) or not all(
                    isinstance(k, str) and isinstance(v, str)
                    for k, v in _headers.items()):
                raise ValueError("headers须dict[str,str]")
            _ua = getattr(config, 'user_agent', None)
            if _ua is not None and not isinstance(_ua, str):
                raise ValueError("user_agent须str")
            _ct = getattr(config, 'timeout', None)
            if _ct is not None and (isinstance(_ct, bool)
                                    or not isinstance(_ct, (int, float))
                                    or int(_ct) != _ct or not (1 <= _ct <= 300)):
                raise ValueError("config timeout须1..300整数")
            _prio, best_endpoint, _url = max(_validated, key=lambda x: x[0])
            _timeout = int(getattr(best_endpoint, 'timeout', None) or _ct or 30)
            # 校验全过才应用
            _old_url = self.config.get('base_url')
            self.config['base_url'] = _url
            self.config['timeout'] = _timeout
            self.timeout = _timeout
            if _url != _old_url:
                self._probe_ok_at = None  # 换端点清旧探活,不冒充新端点健康
            if hasattr(self, 'session') and self.session:
                if _ua:
                    self.session.headers.update({'User-Agent': _ua})
                if _headers:
                    self.session.headers.update(_headers)
                if getattr(best_endpoint, 'headers', None):
                    self.session.headers.update(best_endpoint.headers)
            self.logger.info(f"应用网络配置成功，使用端点: {best_endpoint.name}")
            return True
        except Exception as e:
            self.logger.error(f"应用网络配置失败: {e}")
            return False

    # 真赋值到类:此前只定义嵌套函数从未挂载,三方法为死能力
    EastMoneyStockPlugin.get_default_endpoints = get_default_endpoints
    EastMoneyStockPlugin.get_network_config_schema = get_network_config_schema
    EastMoneyStockPlugin.apply_network_config = apply_network_config

# 插件注册函数


def create_plugin() -> EastMoneyStockPlugin:
    """创建东方财富股票插件实例"""
    return EastMoneyStockPlugin()


# 执行方法绑定
_add_network_config_methods()
