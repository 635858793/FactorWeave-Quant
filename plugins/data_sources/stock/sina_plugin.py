"""
新浪数据源插件

基于FactorWeave-Quant标准插件模板实现的新浪数据源插件，
提供股票实时行情和历史数据。

作者: FactorWeave-Quant团队
版本: 1.0.0
日期: 2024-09-17
"""

import re
import json
import time
import requests
import pandas as pd

def _empty_marked(reason="empty"):
    _d=pd.DataFrame(); _d.attrs["error"]=reason; _d.attrs["degraded"]=True; return _d
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional
from urllib.parse import quote

from loguru import logger
from plugins.templates.standard_data_source_plugin import (
    StandardDataSourcePlugin, PluginConfig,
    PluginConnectionError, PluginDataQualityError
)
from core.plugin_types import AssetType, DataType
from plugins.http_response_cap import response_text_capped


def _sina_text_capped(response):
    # 新浪行情 GBK;requests 常猜 ISO-8859-1 致中文乱码,显式纠正后封顶读
    if not getattr(response, 'encoding', None) or \
            str(response.encoding).lower() in ('iso-8859-1', 'latin-1'):
        try:
            response.encoding = 'gbk'
        except Exception:
            pass
    return response_text_capped(response)



def _sina_list_fields(item):
    """列表行数值/名称域校验:trade正数或None(0=停牌)、volume非负、
    changepercent>=-100、name字符串;坏值置None/''并返回bad标partial。"""
    import math as _m
    _bad = False
    def _num(v):
        nonlocal _bad
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        if isinstance(v, bool):
            _bad = True
            return None
        try:
            _f = float(v)
        except (TypeError, ValueError):
            _bad = True
            return None
        if not _m.isfinite(_f):
            _bad = True
            return None
        return _f
    _trade = _num(item.get('trade'))
    if _trade is not None and _trade < 0:
        _bad = True
        _trade = None
    elif _trade == 0:
        _trade = None  # 停牌无成交价,不冒充0价
    _volume = _num(item.get('volume')) if 'volume' in item else None
    if _volume is not None and _volume < 0:
        _bad = True
        _volume = None
    _chg = _num(item.get('changepercent'))
    if _chg is not None and (_chg < -100.0 or (_chg == -100.0 and _trade)):
        _bad = True
        _chg = None
    _name = item.get('name', '')
    if not isinstance(_name, str) or not _name.strip():
        _bad = True
        _name = _name.strip() if isinstance(_name, str) else ''
    return _trade, _chg, _volume, _name, _bad

class SinaConfig(PluginConfig):
    """新浪插件配置"""

    def __init__(self):
        super().__init__()
        self.api_endpoint = "http://hq.sinajs.cn"
        self.quote_endpoint = "http://hq.sinajs.cn/list="
        self.kline_endpoint = "https://finance.sina.com.cn/realstock/company"

        # 新浪特定配置
        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'Referer': 'https://finance.sina.com.cn/',
            'Accept': 'text/javascript, */*',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8'
        }

        # 市场前缀映射
        self.market_prefix_map = {
            "SH": "sh",      # 上海A股
            "SZ": "sz",      # 深圳A股
            "BJ": "bj",      # 北京A股
            "HK": "rt_hk",   # 港股
            "US": "gb_"      # 美股
        }

        # 支持的市场和频率
        self.supported_markets = ["SH", "SZ", "HK", "US"]
        # R275 扩展: 新浪 getKLineData 支持 5/15/30/60分钟 与 日线(scale=240) 历史K线
        self.supported_frequencies = ["5m", "15m", "30m", "60m", "D"]

        # 请求限制
        self.rate_limit_requests = 100
        self.rate_limit_period = 60
        self.timeout = 10
        self.retry_count = 2


class SinaPlugin(StandardDataSourcePlugin):
    """
    新浪数据源插件

    提供股票、指数的实时行情数据，以及有限的历史数据支持
    """

    def __init__(self):
        """初始化新浪插件"""
        config = SinaConfig()
        super().__init__(
            plugin_id="sina",
            plugin_name="新浪数据源",
            config=config
        )

        # 会话管理
        self._session = None
        self._last_request_time = 0
        self._request_count = 0
        self._rate_limit_reset_time = time.time()

        # 股票代码缓存
        self._stock_codes = {}
        self._stock_codes_loaded = False

        self.logger.info("新浪数据源插件初始化完成")

    # 插件基本信息
    def get_version(self) -> str:
        """获取插件版本"""
        return "1.0.0"

    def get_description(self) -> str:
        """获取插件描述"""
        return "新浪数据源插件，提供A股、港股、美股的实时行情数据"

    def get_author(self) -> str:
        """获取插件作者"""
        return "FactorWeave-Quant团队 <factorweave@example.com>"

    def get_supported_asset_types(self) -> List[AssetType]:
        """获取支持的资产类型"""
        return [
            AssetType.STOCK_A,      # 股票
            AssetType.INDEX       # 指数
        ]

    def get_supported_data_types(self) -> List[DataType]:
        """获取支持的数据类型"""
        return [
            DataType.REAL_TIME_QUOTE,     # 实时行情（主要功能）
            DataType.ASSET_LIST,          # 资产列表（真实API获取）
            DataType.HISTORICAL_KLINE,    # 历史K线（有限支持，仅当日）
            DataType.FUND_FLOW           # 资金流数据（真实API获取）
        ]

    def get_capabilities(self) -> Dict[str, Any]:
        """获取插件能力"""
        return {
            "markets": self.config.supported_markets,
            "frequencies": self.config.supported_frequencies,
            "real_time_support": True,
            "historical_data": True,  # R275 扩展: getKLineData 接口支持 5/15/30/60分钟+日线历史
            "max_symbols_per_request": 100,
            "max_kline_count": 1023,  # 新浪历史K线最多 1023 根
            "rate_limit": f"{self.config.rate_limit_requests} requests/{self.config.rate_limit_period}s",
            "data_delay": "实时（约15秒延迟）",
            "supported_exchanges": ["SSE", "SZSE", "HKEX", "NYSE", "NASDAQ"],
            "special_features": ["多市场支持", "港股美股行情", "快速实时数据"]
        }

    def get_priority(self) -> int:
        """获取插件优先级"""
        return 30  # 中等偏低优先级（主要用于实时行情）

    def get_weight(self) -> float:
        """获取插件权重"""
        return 0.9  # 略低权重，历史数据支持有限

    def get_plugin_info(self):
        """获取插件信息"""
        from core.data_source_extensions import PluginInfo
        from core.plugin_types import AssetType, DataType

        return PluginInfo(
            id="data_sources.sina_plugin",
            name="新浪财经数据源",
            version="2.0.0",
            description="新浪财经数据源插件，专注于实时行情数据",
            author="FactorWeave-Quant Team",
            supported_asset_types=[AssetType.STOCK_A, AssetType.INDEX],
            supported_data_types=self.get_supported_data_types(),
            capabilities={
                'real_time': True,
                'historical': True,  # R275 扩展: 支持最近 1023 根历史K线(5/15/30/60分+日线)
                'fund_flow': True,
                'asset_list': True,
                'rate_limit': 200,  # 每分钟请求数
                'cache_enabled': True,
                'primary_strength': 'real_time_quotes'
            }
        )

    # 连接管理
    def _internal_connect(self, **kwargs) -> bool:
        """内部连接实现"""
        try:
            # 创建会话
            self._session = requests.Session()
            self._session.headers.update(self.config.headers)

            # 配置重试策略
            from requests.adapters import HTTPAdapter
            from urllib3.util.retry import Retry

            retry_strategy = Retry(
                total=self.config.retry_count,
                backoff_factor=0.5,
                status_forcelist=[500, 502, 503, 504],
            )

            adapter = HTTPAdapter(max_retries=retry_strategy)
            self._session.mount("http://", adapter)
            self._session.mount("https://", adapter)

            # 测试连接 - 获取上证指数
            test_url = f"{self.config.quote_endpoint}sh000001"
            response = self._session.get(test_url, timeout=self.config.timeout, stream=True, allow_redirects=False)

            if response.status_code == 200:
                content = _sina_text_capped(response)
                if 'sh000001' in content and len(content) > 50:
                    self.logger.info("新浪数据源连接测试成功")
                    return True
                else:
                    self.logger.error("新浪数据源连接测试失败：返回数据异常")
                    return False
            else:
                self.logger.error(f"新浪数据源连接测试失败：HTTP {response.status_code}")
                return False

        except Exception as e:
            self.logger.error(f"新浪数据源连接失败: {e}")
            return False

    def _internal_disconnect(self) -> bool:
        """内部断开连接实现"""
        try:
            if self._session:
                self._session.close()
                self._session = None

            # 清理缓存
            self._stock_codes.clear()
            self._stock_codes_loaded = False

            self.logger.info("新浪数据源断开连接成功")
            return True

        except Exception as e:
            self.logger.error(f"新浪数据源断开连接失败: {e}")
            return False

    def _test_connection(self) -> bool:
        """连接可用性数据级验证 (R259 覆写基类钩子): HTTP GET sh000001 指数"""
        try:
            if not self._session:
                return False
            test_url = f"{self.config.quote_endpoint}sh000001"
            response = self._session.get(test_url, timeout=self.config.timeout, stream=True, allow_redirects=False)
            if response.status_code == 200:
                content = _sina_text_capped(response)
                return 'sh000001' in content and len(content) > 50
            return False
        except Exception as e:
            self.logger.error(f"新浪数据源连接验证异常: {e}")
            return False

    # IDataSourcePlugin接口实现
    def fetch_data(self, symbol: str, data_type: str, **params) -> Any:
        """获取数据的统一接口"""
        try:
            if data_type == DataType.ASSET_LIST:
                asset_type = params.get('asset_type', AssetType.STOCK_A)
                market = params.get('market')
                return self._internal_get_asset_list(asset_type, market)
            elif data_type == DataType.HISTORICAL_KLINE:
                freq = params.get('freq', 'D')
                start_date = params.get('start_date')
                end_date = params.get('end_date')
                count = params.get('count')
                return self._internal_get_kdata(symbol, freq, start_date, end_date, count)
            elif data_type == DataType.REAL_TIME_QUOTE:
                symbols = params.get('symbols', [symbol])
                return self._internal_get_real_time_quotes(symbols)
            elif data_type == DataType.FUND_FLOW:
                return self._internal_get_fund_flow_data(symbol, **params)
            else:
                raise ValueError(f"不支持的数据类型: {data_type}")
        except Exception as e:
            self.logger.error(f"fetch_data失败: {e}")
            raise

    # 数据获取实现
    def _internal_get_asset_list(self, asset_type: AssetType, market: str = None) -> List[Dict[str, Any]]:
        """获取资产列表"""
        try:
            asset_list = []

            if asset_type == AssetType.STOCK_A:
                asset_list = self._get_stock_list(market)
            elif asset_type == AssetType.INDEX:
                asset_list = self._get_index_list(market)
            else:
                self.logger.warning(f"不支持的资产类型: {asset_type}")
                return []

            self.logger.info(f"获取资产列表成功: {asset_type.value}, 数量: {len(asset_list)}")
            return asset_list

        except Exception as e:
            self.logger.error(f"获取资产列表失败: {e}")
            raise PluginDataQualityError(f"获取{asset_type.value}列表失败: {str(e)}")

    def _internal_get_kdata(self, symbol: str, freq: str = "D",
                            start_date: str = None, end_date: str = None,
                            count: int = None) -> pd.DataFrame:
        """获取K线数据（R275 扩展: 新浪历史K线 + 当日降级兜底）"""
        try:
            # R275 扩展: 优先使用新浪 getKLineData 接口获取历史K线（最近 N 根，最多 1023）
            kline_df = self._fetch_sina_kline(symbol, freq, count)
            if kline_df is not None and not kline_df.empty:
                # 按起止日期裁剪（接口仅返回最近 N 根，无任意起止日期能力）
                try:
                    if start_date:
                        start_ts = pd.to_datetime(str(start_date).replace('-','').replace('/',''), errors='raise')
                        kline_df = kline_df[kline_df.index >= start_ts]
                    if end_date:
                        end_ts = pd.to_datetime(str(end_date).replace('-','').replace('/',''), errors='raise')
                        # date-only end inclusive
                        kline_df = kline_df[kline_df.index <= end_ts + pd.Timedelta(days=1) - pd.Timedelta(nanoseconds=1)]
                except Exception as e:
                    df = pd.DataFrame(); df.attrs['error'] = f'invalid_date_range:{e}'; return df
                if start_date or end_date:
                    if kline_df.empty:
                        df = pd.DataFrame(); df.attrs['error'] = 'no_data_in_range'; return df
                    return kline_df
                if not kline_df.empty:
                    self.logger.debug(f"获取K线数据（历史）: {symbol} freq={freq} rows={len(kline_df)}")
                    return kline_df

            # 兜底: 新浪历史接口不可用/周期不支持时，返回当日实时降级数据
            self.logger.warning("新浪历史K线接口不可用或周期不支持，回退当日降级数据")
            quote_data = self._internal_get_real_time_quotes([symbol])
            if not quote_data:
                return _empty_marked()

            # 当日兜底仅日线且请求区间含今日;否则空+error不冒充历史
            if str(freq).upper() not in ('D','1D','DAY','DAILY'):
                df = pd.DataFrame(); df.attrs['error']='historical_unavailable_for_freq'; return df
            _today = datetime.now().date()
            try:
                if start_date and pd.to_datetime(str(start_date).replace('-','').replace('/','')).date() > _today: raise ValueError('range_after_today')
                if end_date and pd.to_datetime(str(end_date).replace('-','').replace('/','')).date() < _today: raise ValueError('range_before_today')
            except Exception as e:
                df = pd.DataFrame(); df.attrs['error']=f'historical_unavailable:{e}'; return df
            quote = quote_data[0]
            try:
                _price = float(quote.get('price'))
            except Exception:
                _price = float('nan')
            import math as _math
            if not _math.isfinite(_price) or _price <= 0:
                df = pd.DataFrame(); df.attrs['error']='realtime_fallback_invalid_price'; return df
            current_date = datetime.now().strftime('%Y-%m-%d')

            # 构建简单的日线数据
            df = pd.DataFrame({
                'datetime': [pd.to_datetime(current_date)],
                'open': [quote.get('open', quote.get('price', 0))],
                'high': [quote.get('high', quote.get('price', 0))],
                'low': [quote.get('low', quote.get('price', 0))],
                'close': [quote.get('price', 0)],
                'volume': [quote.get('volume', 0)]
            })

            df.set_index('datetime', inplace=True)
            df.attrs['degraded']='realtime_fallback'; df.attrs['partial']=True
            self.logger.debug(f"获取K线数据（当日）: {symbol}")
            return df

        except Exception as e:
            self.logger.error(f"获取K线数据失败: {symbol} - {e}")
            raise

    def _internal_get_real_time_quotes(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """获取实时行情"""
        try:
            if not symbols:
                return []

            # 超单批上限分批请求,不静默截断冒充完整覆盖
            max_symbols = self.get_capabilities()["max_symbols_per_request"]
            if len(symbols) > max_symbols:
                _all, _seen = [], set()
                for _i in range(0, len(symbols), max_symbols):
                    for _q in self._internal_get_real_time_quotes(symbols[_i:_i + max_symbols]):
                        _k = _q.get('symbol')
                        if _k not in _seen:
                            _seen.add(_k); _all.append(_q)
                return _all

            # 转换符号格式
            sina_symbols = []
            _sina_to_original = {}
            for symbol in symbols:
                sina_symbol = self._convert_to_sina_symbol(symbol)
                if sina_symbol and sina_symbol not in _sina_to_original:
                    sina_symbols.append(sina_symbol)
                    _sina_to_original[sina_symbol] = symbol

            if not sina_symbols:
                raise ValueError("没有有效的股票代码")

            # 构建请求URL
            symbols_str = ','.join(sina_symbols)
            url = f"{self.config.quote_endpoint}{symbols_str}"

            # 执行请求
            response = self._make_rate_limited_request(url)

            if response.status_code != 200:
                raise PluginConnectionError(f"API请求失败: HTTP {response.status_code}")

            # 解析响应
            content = _sina_text_capped(response)
            quotes = self._parse_sina_quotes(content, _sina_to_original)

            self.logger.debug(f"获取实时行情成功，数量: {len(quotes)}")
            return quotes

        except Exception as e:
            self.logger.error(f"获取实时行情失败: {e}")
            raise

    # 辅助方法
    # R275 扩展: 新浪历史K线周期映射（系统周期 -> 新浪 scale 分钟数）
    # 支持 5/15/30/60分钟 与 日线(scale=240)；周/月接口不支持返回 None
    _SINA_SCALE_MAP = {
        'd': '240', '1d': '240', 'daily': '240', '240': '240', 'day': '240',
        '5': '5', '5m': '5', '5min': '5',
        '15': '15', '15m': '15', '15min': '15',
        '30': '30', '30m': '30', '30min': '30',
        '60': '60', '60m': '60', '1h': '60', '1hour': '60',
    }

    def _freq_to_sina_scale(self, freq: str) -> Optional[str]:
        """系统周期 -> 新浪 scale（分钟数）；不支持的周期返回 None"""
        key = str(freq or 'D').strip().lower()
        return self._SINA_SCALE_MAP.get(key)

    def _fetch_sina_kline(self, symbol: str, freq: str = "D",
                          count: Optional[int] = None) -> pd.DataFrame:
        """从新浪 getKLineData 接口获取历史K线（最近 N 根，最多 1023）"""
        try:
            if self._session is None:
                self.logger.debug("新浪插件未连接，跳过历史K线请求")
                return _empty_marked()

            scale = self._freq_to_sina_scale(freq)
            if scale is None:
                self.logger.debug(f"新浪不支持周期 {freq}，跳过历史K线")
                return _empty_marked()

            sina_symbol = self._convert_to_sina_symbol(symbol)
            if not sina_symbol:
                return _empty_marked()

            if count is not None and (isinstance(count,bool) or not isinstance(count,int) or count<=0):
                self.logger.warning(f"新浪count非法拒绝: {count!r}")
                return _empty_marked()
            datalen = min(count or 500, 1023)
            _truncated = bool(count and count>1023)
            url = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/"
                   "var%20_data=/CN_MarketDataService.getKLineData")
            params = {'symbol': sina_symbol, 'scale': scale, 'ma': 'no', 'datalen': datalen}

            response = self._make_rate_limited_request(url, params)
            if response is None or response.status_code != 200:
                self.logger.warning(
                    f"新浪历史K线请求失败: HTTP {response.status_code if response else '无响应'}")
                return _empty_marked()

            # JSONP 响应: var _data=[{...},...]; 提取数组部分
            content = _sina_text_capped(response)
            match = re.search(r'\[.*\]', content, re.S)
            if not match:
                self.logger.warning("新浪历史K线返回格式异常（无JSON数组）")
                return _empty_marked()

            rows = json.loads(match.group(0))
            if not rows:
                return _empty_marked()

            df = pd.DataFrame(rows)
            if not {'day','open','high','low','close','volume'} <= set(df.columns):
                return _empty_marked()
            df['datetime'] = pd.to_datetime(df['day'], errors='coerce')
            for col in ['open', 'high', 'low', 'close', 'volume']:
                df[col] = pd.to_numeric(df[col], errors='coerce')
            _n0=len(df)
            import numpy as _np
            from core.future_gate import future_mask as _fm221
            _bad=(df['datetime'].isna() | _fm221(df['datetime'])
                  | ~_np.isfinite(df[['open','high','low','close','volume']].astype(float)).all(axis=1)
                  | (df[['open','high','low','close']]<=0).any(axis=1)
                  | (df['volume']<0) | (df['high']<df[['open','close']].max(axis=1))
                  | (df['low']>df[['open','close']].min(axis=1))
                  | df.duplicated(subset=['datetime'],keep=False))
            df=df.loc[~_bad].sort_values('datetime')
            df = df.set_index('datetime')
            df = df[['open', 'high', 'low', 'close', 'volume']]
            if _truncated or len(df)<_n0:
                df.attrs['partial']=True; df.attrs['degraded']=True
                if _truncated: df.attrs['truncated']=True
                df.attrs['bad_rows']=int(_n0-len(df))
            if df.empty:
                df.attrs['error']='no_valid_klines'; df.attrs['degraded']=True
            self.logger.debug(f"新浪历史K线获取成功: {sina_symbol} scale={scale} rows={len(df)}")
            return df

        except Exception as e:
            self.logger.error(f"新浪历史K线获取失败: {symbol} - {e}")
            return _empty_marked()

    def _convert_to_sina_symbol(self, symbol: str) -> str:
        """将标准股票代码转换为新浪格式"""
        try:
            from core.symbol_identity import a_share_market_code
            _mkt, _code = a_share_market_code(symbol)
            if _mkt is None:
                return None
            prefix = self.config.market_prefix_map.get(_mkt, _mkt.lower())
            return f"{prefix}{_code}"

        except Exception as e:
            self.logger.error(f"转换股票代码失败: {symbol} - {e}")
            return None

    def _parse_sina_quotes(self, content: str, original_symbols: List[str]) -> List[Dict[str, Any]]:
        """解析新浪行情数据"""
        quotes = []

        try:
            # 按行分割数据
            lines = content.strip().split('\n')

            for i, line in enumerate(lines):
                if not line or 'hq_str_' not in line:
                    continue

                # 提取股票代码和数据
                match = re.search(r'hq_str_(\w+)="([^"]*)"', line)
                if not match:
                    continue

                sina_symbol = match.group(1)
                data_str = match.group(2)

                if not data_str:
                    continue

                # 解析数据字段
                fields = data_str.split(',')
                if len(fields) < 30:  # A股数据至少30个字段
                    continue

                # 身份以响应 sina_symbol 反查请求映射,行序不可信;映射外丢弃防串号
                if isinstance(original_symbols, dict):
                    original_symbol = original_symbols.get(sina_symbol)
                    if original_symbol is None:
                        continue
                else:
                    original_symbol = self._convert_from_sina_symbol(sina_symbol)
                    if original_symbol is None:
                        continue

                # 构建行情数据
                quote = self._build_quote_from_fields(fields, original_symbol, sina_symbol)
                if quote:
                    quotes.append(quote)

            return quotes

        except Exception as e:
            self.logger.error(f"解析新浪行情数据失败: {e}")
            return []

    def _build_quote_from_fields(self, fields: List[str], original_symbol: str, sina_symbol: str) -> Dict[str, Any]:
        """从字段数组构建行情数据"""
        try:
            if len(fields) < 30:
                return None

            _src_ts = f"{fields[30]} {fields[31]}" if len(fields) > 31 and fields[30] and fields[31] else None
            _stale_unknown=True
            if _src_ts:
                try:
                    _ts=datetime.strptime(_src_ts,'%Y-%m-%d %H:%M:%S')
                    from core.future_gate import moment_is_future as _mif221
                    if _mif221(_ts):
                        return None
                    _stale_unknown=False
                except ValueError:
                    _src_ts=None
            import math as _m
            def _f(i):
                if not fields[i]: return None
                _v=float(fields[i])
                return _v if _m.isfinite(_v) else None
            _o,_pc,_pr,_h,_l=_f(1),_f(2),_f(3),_f(4),_f(5)
            _vol=_f(8); _amt=_f(9)
            if any(v is not None and v<0 for v in (_o,_pc,_h,_l,_vol,_amt)):
                return None
            if _pr is not None and _pr<=0: _pr=None
            quote = {
                'symbol': original_symbol,
                'code': self._extract_code_from_symbol(original_symbol),
                'name': fields[0],
                'open': _o, 'pre_close': _pc, 'price': _pr, 'high': _h, 'low': _l,
                'volume': (int(_vol) if _vol is not None else None),
                'amount': _amt,
                'timestamp': _src_ts,
                'received_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'stale_unknown': _stale_unknown,
                'market': self._get_market_from_sina_symbol(sina_symbol)
            }

            # 计算涨跌额和涨跌幅;价格缺失不编造0涨跌
            if quote['price'] and quote['pre_close']:
                quote['change'] = quote['price'] - quote['pre_close']
                quote['change_pct'] = (quote['change'] / quote['pre_close']) * 100
            else:
                quote['change'] = None
                quote['change_pct'] = None

            return quote

        except Exception as e:
            self.logger.error(f"构建行情数据失败: {e}")
            return None

    def _convert_from_sina_symbol(self, sina_symbol: str) -> str:
        """将新浪格式转换回标准格式"""
        try:
            if sina_symbol.startswith('sh'):
                return f"{sina_symbol[2:]}.SH"
            elif sina_symbol.startswith('sz'):
                return f"{sina_symbol[2:]}.SZ"
            elif sina_symbol.startswith('rt_hk'):
                return f"{sina_symbol[5:]}.HK"
            elif sina_symbol.startswith('gb_'):
                return f"{sina_symbol[3:]}.US"
            elif sina_symbol.startswith('bj'):
                return f"{sina_symbol[2:]}.BJ"
            else:
                return None

        except Exception:
            return None

    def _extract_code_from_symbol(self, symbol: str) -> str:
        """从symbol中提取代码"""
        if '.' in symbol:
            return symbol.split('.')[0]
        return symbol

    def _get_market_from_sina_symbol(self, sina_symbol: str) -> str:
        """从新浪符号获取市场"""
        if sina_symbol.startswith('sh'):
            return 'SH'
        elif sina_symbol.startswith('sz'):
            return 'SZ'
        elif sina_symbol.startswith('rt_hk'):
            return 'HK'
        elif sina_symbol.startswith('gb_'):
            return 'US'
        elif sina_symbol.startswith('bj'):
            return 'BJ'
        else:
            return None

    def _get_stock_list(self, market: str = None) -> List[Dict[str, Any]]:
        """获取股票列表（使用真实API，支持分页获取所有股票）"""
        stocks = []; self.last_error=None; self.last_partial=False; _seen_symbols=set()

        try:
            # 使用新浪真实的股票列表API
            url = "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"

            page = 1
            max_pages = 100  # 设置最大页数限制，避免无限循环
            start_time = time.time()  # 记录开始时间

            self.logger.info("开始分页获取股票列表...")

            while page <= max_pages:
                params = {
                    'page': page,
                    'num': 100,  # 新浪API限制每页最多100条
                    'sort': 'symbol',
                    'asc': 1,
                    'node': 'hs_a'  # A股市场
                }

                try:
                    response = self._session.get(url, params=params, timeout=self.config.timeout, stream=True, allow_redirects=False)
                    if response.status_code != 200:
                        self.last_error=f'partial_page_{page}: http_{response.status_code}'; self.last_partial=True
                        self.logger.error(f"获取股票列表第{page}页失败: HTTP {response.status_code}")
                        break

                    from core.strict_json import strict_json_loads as _sj
                    data = _sj(_sina_text_capped(response))

                    if not isinstance(data, list):
                        self.last_error=f'partial_page_{page}: bad_format'; self.last_partial=True
                        self.logger.error(f"第{page}页股票列表数据格式异常")
                        break

                    # 如果返回空数据，说明已经获取完所有数据
                    if not data:
                        self.logger.info(f"第{page}页无数据，股票列表获取完成")
                        break

                    page_stocks = 0
                    for item in data:
                        if not isinstance(item, dict) or 'symbol' not in item:
                            self.last_partial=True
                            if not self.last_error: self.last_error='malformed_rows_dropped'
                            continue

                        # 解析股票信息
                        symbol = item.get('symbol', '')
                        code = item.get('code', '')
                        name = item.get('name', '')

                        from core.symbol_identity import a_share_market_code as _amc, identity_conflict as _idc
                        # symbol/code 全身份互核:冲突整行剔除标 partial,不静默改标
                        _id_vals=[v for v in (symbol, code) if v is not None and str(v).strip()!='']
                        if not isinstance(symbol, str) or not _id_vals or _idc(_id_vals):
                            self.last_partial=True
                            if not self.last_error: self.last_error='identity_conflict_rows_dropped'
                            continue
                        _cand = symbol[2:] if symbol[:2] in ('sh','sz','bj') else code
                        stock_market, _bare = _amc(f"{_cand}.{symbol[:2].upper()}") if symbol[:2] in ('sh','sz','bj') else _amc(code)
                        if stock_market is None:
                            self.last_partial=True
                            if not self.last_error: self.last_error='invalid_identity_rows_dropped'
                            continue
                        code=_bare
                        if market and stock_market != market:
                            continue
                        _canon = f"{code}.{stock_market}"
                        if _canon in _seen_symbols:
                            self.last_partial=True
                            if not self.last_error: self.last_error='duplicate_symbols_dropped'
                            continue
                        _seen_symbols.add(_canon)
                        _trade, _chg, _vol, _name, _bad = _sina_list_fields(item)
                        if _bad:
                            self.last_partial=True
                            if not self.last_error: self.last_error='invalid_list_fields_sanitized'
                        stocks.append({
                            'symbol': _canon,
                            'code': code,
                            'name': _name,
                            'market': stock_market,
                            'asset_type': 'STOCK',
                            'trade': _trade,
                            'changepercent': _chg,
                            'volume': _vol
                        })
                        page_stocks += 1

                    # 每10页输出一次进度，减少日志开销
                    if page % 10 == 0 or page <= 5:
                        self.logger.debug(f"第{page}页获取股票 {page_stocks}/{len(data)} 个（市场过滤: {market or 'ALL'}）")
                    page += 1

                except Exception as page_error:
                    self.last_error = f'partial_page_{page}: {page_error}'; self.last_partial=True
                    self.logger.error(f"获取第{page}页股票列表失败: {page_error}")
                    break

            if page > max_pages and not getattr(self,'last_partial',False):
                # 100页上限截断:未见空页证明取完,不得冒充完整列表
                self.last_partial=True
                self.last_error=f'truncated_at_max_pages_{max_pages}'
            if getattr(self,'last_partial',False):
                for _r in stocks: _r['partial']=True; _r['degraded']=True
            elapsed_time = time.time() - start_time
            self.logger.info(f"股票列表获取完成: 总计 {len(stocks)} 个股票（共获取 {page-1} 页，耗时 {elapsed_time:.2f}秒）")
            return stocks

        except Exception as e:
            self.last_error = str(e)
            self.logger.error(f"获取股票列表失败: {e}")
            return []

    def _get_index_list(self, market: str = None) -> List[Dict[str, Any]]:
        """获取指数列表（使用真实API，支持分页获取所有指数）"""
        indices = []; self.last_error=None; self.last_partial=False; _seen_symbols=set()

        try:
            # 新浪指数列表API
            url = "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"

            page = 1
            max_pages = 50  # 指数数量相对较少，限制页数

            self.logger.info("开始分页获取指数列表...")

            while page <= max_pages:
                params = {
                    'page': page,
                    'num': 100,  # 新浪API限制每页最多100条
                    'sort': 'symbol',
                    'asc': 1,
                    'node': 'zhishu_A'  # A股指数
                }

                try:
                    response = self._session.get(url, params=params, timeout=self.config.timeout, stream=True, allow_redirects=False)
                    if response.status_code != 200:
                        self.last_error=f'partial_page_{page}: http_{response.status_code}'; self.last_partial=True
                        self.logger.warning(f"获取指数列表第{page}页失败: HTTP {response.status_code}")
                        break

                    from core.strict_json import strict_json_loads as _sj
                    data = _sj(_sina_text_capped(response))

                    if not isinstance(data, list):
                        self.last_error=f'partial_page_{page}: bad_format'; self.last_partial=True
                        self.logger.warning(f"第{page}页指数列表数据格式异常")
                        break

                    # 如果返回空数据，说明已经获取完所有数据
                    if not data:
                        self.logger.info(f"第{page}页无数据，指数列表获取完成")
                        break

                    page_indices = 0
                    for item in data:
                        if not isinstance(item, dict) or 'symbol' not in item:
                            self.last_partial=True
                            if not self.last_error: self.last_error='malformed_rows_dropped'
                            continue

                        # 解析指数信息
                        symbol = item.get('symbol', '')
                        code = item.get('code', '')
                        name = item.get('name', '')

                        # 未知市场不猜 SZ:前缀须 sh/sz/bj 且与 code 互核,冲突/未知剔除标 partial
                        # 指数代码段与个股市场推导不同(000001.SH),只核前缀/裸码一致
                        from core.symbol_identity import symbols_match as _sm2, parse_symbol as _ps2
                        _pfx = symbol[:2] if isinstance(symbol,str) else ''
                        _cm, _cbare = _ps2(code) if code else (None, '')
                        if _pfx not in ('sh','sz','bj') or len(_cbare)!=6 or not _cbare.isdigit() \
                                or not _sm2(symbol, code) or (_cm not in (None, _pfx.upper())):
                            self.last_partial=True
                            if not self.last_error: self.last_error='index_identity_or_market_unknown_rows_dropped'
                            continue
                        index_market = _pfx.upper(); code = _cbare

                        # 市场过滤
                        if market and index_market != market:
                            continue
                        _canon = f"{code}.{index_market}"
                        if _canon in _seen_symbols:
                            self.last_partial=True
                            if not self.last_error: self.last_error='duplicate_symbols_dropped'
                            continue
                        _seen_symbols.add(_canon)
                        _trade, _chg, _vol, _name, _bad = _sina_list_fields(item)
                        if _bad:
                            self.last_partial=True
                            if not self.last_error: self.last_error='invalid_list_fields_sanitized'
                        indices.append({
                            'symbol': _canon,
                            'code': code,
                            'name': _name,
                            'market': index_market,
                            'asset_type': 'INDEX',
                            'trade': _trade,
                            'changepercent': _chg,
                            'volume': _vol
                        })
                        page_indices += 1

                    self.logger.debug(f"第{page}页获取指数 {page_indices}/{len(data)} 个（市场过滤: {market or 'ALL'}）")
                    page += 1

                except Exception as page_error:
                    self.last_error=f'partial_page_{page}: {page_error}'; self.last_partial=True
                    self.logger.error(f"获取第{page}页指数列表失败: {page_error}")
                    break

            if page > max_pages and not getattr(self,'last_partial',False):
                self.last_partial=True
                self.last_error=f'truncated_at_max_pages_{max_pages}'
            # 如果没有获取到数据，使用主要指数
            if not indices:
                self.logger.info("未获取到指数数据，使用主要指数")
                return self._get_major_indices(market)

            if getattr(self,'last_partial',False):
                for _r in indices: _r['partial']=True; _r['degraded']=True
            self.logger.info(f"指数列表获取完成: 总计 {len(indices)} 个指数（共获取 {page-1} 页）")
            return indices

        except Exception as e:
            self.logger.error(f"获取指数列表失败: {e}，使用主要指数")
            return self._get_major_indices(market)

    def _get_major_indices(self, market: str = None) -> List[Dict[str, Any]]:
        """获取主要指数（备用方案,显式降级标记）"""
        self.last_partial=True
        if not getattr(self,'last_error',None): self.last_error='index_list_fallback_major_only'
        major_indices = [
            {'code': '000001', 'name': '上证指数', 'market': 'SH'},
            {'code': '399001', 'name': '深证成指', 'market': 'SZ'},
            {'code': '399006', 'name': '创业板指', 'market': 'SZ'},
            {'code': '000300', 'name': '沪深300', 'market': 'SH'},
            {'code': '000016', 'name': '上证50', 'market': 'SH'}
        ]

        indices = []
        for idx in major_indices:
            if market is None or idx['market'] == market:
                indices.append({
                    'symbol': f"{idx['code']}.{idx['market']}",
                    'code': idx['code'],
                    'name': idx['name'],
                    'market': idx['market'],
                    'asset_type': 'INDEX',
                    'partial': True, 'degraded': True, 'source': 'hardcoded_major_indices_fallback'
                })
        return indices

    def _make_rate_limited_request(self, url: str, params: Dict = None) -> requests.Response:
        """频率限制请求:检查+占位+发送同锁串行,失败也计数,配置非法用默认。"""
        import threading as _th, math as _math
        if '_rate_lock' not in self.__dict__:
            self._rate_lock = _th.Lock()
        _limit = getattr(self.config, 'rate_limit_requests', 100)
        _period = getattr(self.config, 'rate_limit_period', 60)
        if isinstance(_limit, bool) or not isinstance(_limit, (int, float)) or not _math.isfinite(_limit) or _limit <= 0:
            _limit = 100
        if isinstance(_period, bool) or not isinstance(_period, (int, float)) or not _math.isfinite(_period) or _period <= 0:
            _period = 60
        with self._rate_lock:
            current_time = time.time()
            if current_time - self._rate_limit_reset_time >= _period:
                self._request_count = 0
                self._rate_limit_reset_time = current_time
            if self._request_count >= _limit:
                sleep_time = _period - (current_time - self._rate_limit_reset_time)
                if sleep_time > 0:
                    time.sleep(sleep_time)
                    self._request_count = 0
                    self._rate_limit_reset_time = time.time()
            time_since_last = time.time() - self._last_request_time
            if time_since_last < 0.2:
                time.sleep(0.2 - time_since_last)
            self._request_count += 1  # 先占位,失败也计数防无限锤接口
            self._last_request_time = time.time()
            try:
                if params:
                    return self._session.get(url, params=params, timeout=self.config.timeout, stream=True, allow_redirects=False)
                return self._session.get(url, timeout=self.config.timeout, stream=True, allow_redirects=False)
            except requests.RequestException as e:
                self.logger.error(f"请求失败: {url} - {e}")
                raise PluginConnectionError(f"网络请求失败: {str(e)}")

    def _internal_get_fund_flow_data(self, symbol: str, **params) -> pd.DataFrame:
        """获取资金流数据（使用真实API）"""
        try:
            # 转换为新浪股票代码格式
            sina_symbol = self._convert_to_sina_symbol(symbol)
            if not sina_symbol:
                self.logger.error(f"无法转换股票代码: {symbol}")
                return _empty_marked()

            # 资金流数据API
            url = "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_qsfx_zjlrqs"
            _days=params.get('days', 20)
            if isinstance(_days,bool) or not isinstance(_days,int) or not (1<=_days<=365):
                self.last_error=f'invalid_days:{_days!r}'; return _empty_marked(self.last_error)
            params_dict = {
                'daima': sina_symbol,
                'num': _days
            }

            response = self._session.get(url, params=params_dict, timeout=self.config.timeout, stream=True, allow_redirects=False)
            if response.status_code != 200:
                self.logger.error(f"资金流API请求失败: HTTP {response.status_code}")
                return _empty_marked()

            # 新浪返回的是JSON格式
            content = _sina_text_capped(response)
            if content and content != 'null':
                try:
                    import json
                    data = json.loads(content)

                    if not isinstance(data, list):
                        self.logger.warning(f"资金流数据格式异常: {symbol}")
                        return _empty_marked()

                    fund_flow_data = []
                    for item in data:
                        if isinstance(item, dict):
                            try:
                                # 新的数据格式：字典类型
                                from core.symbol_identity import a_share_market_code as _amc2
                                _fm,_fc=_amc2(symbol)
                                fund_flow_data.append({
                                    'symbol': f'{_fc}.{_fm}' if _fm else str(symbol),
                                    'date': item.get('opendate', ''),
                                    'close_price': (float(item['trade']) if item.get('trade') not in (None,'') else None),
                                    'change_ratio': (float(item['changeratio']) if item.get('changeratio') not in (None,'') else None),
                                    'turnover': (float(item['turnover']) if item.get('turnover') not in (None,'') else None),
                                    'net_amount': (float(item['netamount']) if item.get('netamount') not in (None,'') else None),
                                    'ratio_amount': (float(item['ratioamount']) if item.get('ratioamount') not in (None,'') else None),
                                    'main_net_inflow': (float(item['r0_net']) if item.get('r0_net') not in (None,'') else None),
                                    'main_ratio': (float(item['r0_ratio']) if item.get('r0_ratio') not in (None,'') else None)
                                })
                            except (ValueError, TypeError) as e:
                                self.logger.warning(f"解析资金流数据行失败: {item} - {e}")
                                continue

                    if fund_flow_data:
                        df = pd.DataFrame(fund_flow_data)
                        df['date'] = pd.to_datetime(df['date'], errors='coerce')
                        import numpy as _np
                        _n0=len(df)
                        _num_cols=[c for c in df.columns if c not in ('date','symbol')]
                        for _c in _num_cols: df[_c]=pd.to_numeric(df[_c],errors='coerce')
                        from core.future_gate import future_mask as _fm221
                        _bad=df['date'].isna() | _fm221(df['date'], date_only=True) | df.duplicated(subset=['date'],keep=False)
                        if 'close_price' in df: _bad=_bad | ~_np.isfinite(df['close_price'].astype(float)) | (df['close_price']<=0)
                        if 'turnover' in df: _bad=_bad | (df['turnover']<0)
                        df=df.loc[~_bad].sort_values('date')
                        if len(df)<_n0:
                            df.attrs['partial']=True; df.attrs['degraded']=True; df.attrs['bad_rows']=int(_n0-len(df))
                        df.set_index('date', inplace=True)

                        self.logger.info(f"获取资金流数据成功: {symbol}, 数量: {len(df)}")
                        return df

                except json.JSONDecodeError as e:
                    self.logger.error(f"解析资金流JSON数据失败: {e}")

            self.logger.warning(f"资金流数据为空: {symbol}")
            return _empty_marked()

        except Exception as e:
            self.logger.error(f"获取资金流数据失败: {symbol} - {e}")
            return _empty_marked()

    # 注意：新浪财经不提供真正的基本面数据（PE、PB等）API
    # etag.php接口返回的仍然是行情数据格式，不是基本面数据
    # 因此已删除该功能，以避免误导用户


# 插件注册
def create_plugin() -> SinaPlugin:
    """创建插件实例"""
    return SinaPlugin()


# 用于兼容性的别名
SinaDataSourcePlugin = SinaPlugin
